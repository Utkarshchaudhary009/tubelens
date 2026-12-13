"""Adaptive uvicorn worker autoscaler using SO_REUSEPORT and shared load files.

Uvicorn's built-in ``--workers N`` supervisor uses a fixed worker count chosen at
startup. When running behind ``cloudflared`` on a single host, this module starts
``min_workers`` (default 1) processes bound with ``SO_REUSEPORT`` and scales the
pool up toward ``max_workers`` as concurrent in-flight requests/streams climb,
then gracefully retires idle excess workers back down to ``min_workers``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger("antra_scaler")


def default_max_workers() -> int:
    cpus = os.cpu_count() or 4
    return max(4, min(8, cpus * 2))


def _env_int(name: str, default: int) -> int:
    try:
        val = int(os.environ.get(name, "").strip())
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


class LoadTracker:
    """Per-worker in-flight counter published to ``ANTRA_LOAD_DIR`` when set."""

    def __init__(self, load_dir: Optional[str | Path] = None):
        self._lock = threading.Lock()
        self._in_flight = 0
        raw = load_dir if load_dir is not None else os.environ.get("ANTRA_LOAD_DIR", "").strip()
        self._load_dir: Optional[Path] = Path(raw) if raw else None
        self._pid = os.getpid()
        if self._load_dir is not None:
            self._load_dir.mkdir(parents=True, exist_ok=True)
            self._write_locked()

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def enter(self) -> int:
        with self._lock:
            self._in_flight += 1
            val = self._in_flight
            self._write_locked()
            return val

    def exit(self) -> int:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            val = self._in_flight
            self._write_locked()
            return val

    def _write_locked(self) -> None:
        if self._load_dir is None:
            return
        target = self._load_dir / f"{self._pid}.json"
        payload = json.dumps({
            "pid": self._pid,
            "in_flight": self._in_flight,
            "updated_at": time.time(),
        })
        fd, tmp_name = tempfile.mkstemp(dir=self._load_dir, prefix=f".{self._pid}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, target)
        except Exception:  # noqa: BLE001 - load reporting must never break requests
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


_tracker: Optional[LoadTracker] = None
_tracker_lock = threading.Lock()


def get_load_tracker() -> LoadTracker:
    global _tracker
    if _tracker is None:
        with _tracker_lock:
            if _tracker is None:
                _tracker = LoadTracker()
    return _tracker


def reset_load_tracker(load_dir: Optional[str | Path] = None) -> LoadTracker:
    global _tracker
    with _tracker_lock:
        _tracker = LoadTracker(load_dir=load_dir)
        return _tracker


def read_worker_loads(load_dir: Path, pids: list[int]) -> list[tuple[int, int]]:
    """Return ``[(pid, in_flight), ...]`` in ``pids`` order."""
    loads: list[tuple[int, int]] = []
    for pid in pids:
        path = load_dir / f"{pid}.json"
        in_flight = 0
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                in_flight = max(0, int(data.get("in_flight", 0)))
        except (OSError, ValueError, TypeError):
            in_flight = 0
        loads.append((pid, in_flight))
    return loads


@dataclass(frozen=True)
class ScaleDecision:
    action: str  # "hold" | "scale_up" | "scale_down"
    delta: int = 0
    target_pid: Optional[int] = None


def decide_scale_action(
    live_workers: list[tuple[int, int]],
    *,
    min_workers: int,
    max_workers: int,
    scale_up_threshold: int,
    now: float,
    last_busy_at: float,
    last_scale_up_at: float,
    last_scale_down_at: float,
    scale_up_cooldown: float = 3.0,
    scale_down_cooldown: float = 15.0,
    scale_down_idle: float = 60.0,
) -> ScaleDecision:
    """Compute the next scaling step from worker loads and cooldown timers."""
    count = len(live_workers)
    if count < min_workers:
        return ScaleDecision("scale_up", delta=min_workers - count)

    total_in_flight = sum(load for _, load in live_workers)
    threshold = max(1, scale_up_threshold)

    if (
        count < max_workers
        and total_in_flight >= count * threshold
        and (now - last_scale_up_at) >= scale_up_cooldown
    ):
        desired = min(max_workers, max(count + 1, math.ceil(total_in_flight / threshold)))
        step = min(2, desired - count)
        if step > 0:
            return ScaleDecision("scale_up", delta=step)

    if (
        count > min_workers
        and total_in_flight == 0
        and (now - last_busy_at) >= scale_down_idle
        and (now - last_scale_down_at) >= scale_down_cooldown
    ):
        # Retire the newest idle worker first.
        for pid, load in reversed(live_workers):
            if load == 0:
                return ScaleDecision("scale_down", delta=1, target_pid=pid)

    return ScaleDecision("hold")


def _bind_reuseport_socket(host: str, port: int, *, reuse_port: bool) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if reuse_port and hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind((host, port))
    sock.listen(256)
    sock.set_inheritable(True)
    return sock


def run_worker(host: str, port: int, timeout_keep_alive: int, *, reuse_port: bool) -> None:
    import uvicorn

    sock = _bind_reuseport_socket(host, port, reuse_port=reuse_port)
    config = uvicorn.Config(
        "app.main:app",
        host=host,
        port=port,
        timeout_keep_alive=timeout_keep_alive,
        log_level="info",
    )
    server = uvicorn.Server(config)
    try:
        asyncio.run(server.serve(sockets=[sock]))
    finally:
        try:
            sock.close()
        except OSError:
            pass


class WorkerSupervisor:
    """Manages a dynamic pool of uvicorn child processes."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        min_workers: int = 1,
        max_workers: Optional[int] = None,
        scale_up_in_flight: int = 2,
        scale_down_idle: float = 60.0,
        timeout_keep_alive: int = 30,
        check_interval: float = 0.5,
        load_dir: Optional[Path] = None,
    ):
        self.host = host
        self.port = port
        self.reuse_port = hasattr(socket, "SO_REUSEPORT")
        self.min_workers = max(1, min_workers)
        raw_max = max_workers if max_workers is not None else default_max_workers()
        self.max_workers = max(self.min_workers, raw_max if self.reuse_port else 1)
        self.scale_up_in_flight = max(1, scale_up_in_flight)
        self.scale_down_idle = max(1.0, scale_down_idle)
        self.scale_down_cooldown = min(15.0, self.scale_down_idle)
        self.timeout_keep_alive = timeout_keep_alive
        self.check_interval = check_interval
        raw_load_dir = load_dir if load_dir is not None else os.environ.get("ANTRA_LOAD_DIR", "").strip()
        self._owns_load_dir = not bool(raw_load_dir)
        if raw_load_dir:
            self.load_dir = Path(raw_load_dir)
            self.load_dir.mkdir(parents=True, exist_ok=True)
        else:
            self.load_dir = Path(tempfile.mkdtemp(prefix="afterlife-load-"))
        self._workers: list[subprocess.Popen] = []
        self._stop = False

    def _spawn_worker(self) -> subprocess.Popen:
        env = os.environ.copy()
        env["ANTRA_LOAD_DIR"] = str(self.load_dir)
        env["AFTERLIFE_SCALE_UP_IN_FLIGHT"] = str(self.scale_up_in_flight)
        cmd = [
            sys.executable,
            "-m",
            "app.scaler",
            "--worker",
            "--host",
            self.host,
            "--port",
            str(self.port),
            "--timeout-keep-alive",
            str(self.timeout_keep_alive),
        ]
        if not self.reuse_port:
            cmd.append("--no-reuseport")
        proc = subprocess.Popen(cmd, env=env)
        self._workers.append(proc)
        logger.info("Spawned worker pid=%s (pool=%d)", proc.pid, len(self._workers))
        return proc

    def _remove_load_file(self, pid: int) -> None:
        try:
            (self.load_dir / f"{pid}.json").unlink(missing_ok=True)
        except OSError:
            pass

    def _reap_dead(self) -> None:
        alive: list[subprocess.Popen] = []
        for proc in self._workers:
            rc = proc.poll()
            if rc is not None:
                logger.warning("Worker pid=%s exited (rc=%s)", proc.pid, rc)
                self._remove_load_file(proc.pid)
            else:
                alive.append(proc)
        self._workers = alive

    def _retire_worker(self, pid: int) -> None:
        for idx, proc in enumerate(self._workers):
            if proc.pid == pid:
                logger.info("Retiring idle worker pid=%s (pool=%d)", pid, len(self._workers) - 1)
                proc.terminate()
                self._workers.pop(idx)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                self._remove_load_file(pid)
                return

    def shutdown(self) -> None:
        self._stop = True
        for proc in self._workers:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + 10.0
        for proc in self._workers:
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
            self._remove_load_file(proc.pid)
        self._workers.clear()
        if self._owns_load_dir:
            import shutil
            shutil.rmtree(self.load_dir, ignore_errors=True)

    def run(self) -> None:
        def _handle_sig(signum, _frame):  # noqa: ARG001
            self._stop = True

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _handle_sig)
            signal.signal(signal.SIGINT, _handle_sig)

        for _ in range(self.min_workers):
            self._spawn_worker()

        now = time.monotonic()
        last_busy_at = now
        last_scale_up_at = 0.0
        last_scale_down_at = 0.0

        try:
            while not self._stop:
                time.sleep(self.check_interval)
                if self._stop:
                    break
                self._reap_dead()
                now = time.monotonic()
                pids = [p.pid for p in self._workers]
                loads = read_worker_loads(self.load_dir, pids)
                if sum(load for _, load in loads) > 0:
                    last_busy_at = now

                decision = decide_scale_action(
                    loads,
                    min_workers=self.min_workers,
                    max_workers=self.max_workers,
                    scale_up_threshold=self.scale_up_in_flight,
                    now=now,
                    last_busy_at=last_busy_at,
                    last_scale_up_at=last_scale_up_at,
                    last_scale_down_at=last_scale_down_at,
                    scale_down_cooldown=self.scale_down_cooldown,
                    scale_down_idle=self.scale_down_idle,
                )
                if decision.action == "scale_up":
                    for _ in range(decision.delta):
                        self._spawn_worker()
                    last_scale_up_at = now
                elif decision.action == "scale_down" and decision.target_pid is not None:
                    self._retire_worker(decision.target_pid)
                    last_scale_down_at = now
        finally:
            self.shutdown()


def main(argv: Optional[list[str]] = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="Adaptive Afterlife API worker supervisor")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-reuseport", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--min-workers", type=int, default=_env_int("AFTERLIFE_MIN_WORKERS", 1))
    parser.add_argument("--max-workers", type=int, default=_env_int("AFTERLIFE_MAX_WORKERS", default_max_workers()))
    parser.add_argument("--scale-up-in-flight", type=int, default=_env_int("AFTERLIFE_SCALE_UP_IN_FLIGHT", 2))
    parser.add_argument("--scale-down-idle", type=float, default=float(_env_int("AFTERLIFE_SCALE_DOWN_IDLE", 60)))
    parser.add_argument("--timeout-keep-alive", type=int, default=30)
    args = parser.parse_args(argv)

    if args.worker:
        run_worker(
            args.host,
            args.port,
            args.timeout_keep_alive,
            reuse_port=not args.no_reuseport,
        )
        return

    supervisor = WorkerSupervisor(
        host=args.host,
        port=args.port,
        min_workers=args.min_workers,
        max_workers=args.max_workers,
        scale_up_in_flight=args.scale_up_in_flight,
        scale_down_idle=args.scale_down_idle,
        timeout_keep_alive=args.timeout_keep_alive,
    )
    supervisor.run()


if __name__ == "__main__":
    main()
