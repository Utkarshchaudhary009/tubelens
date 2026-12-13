"""Tests for the adaptive worker autoscaler and LoadTracker."""
from __future__ import annotations

import os
import socket
import threading
import time

from app.scaler import (
    LoadTracker,
    WorkerSupervisor,
    decide_scale_action,
    read_worker_loads,
    reset_load_tracker,
)


def test_decide_scale_action_recovers_below_min():
    d = decide_scale_action(
        [],
        min_workers=2,
        max_workers=6,
        scale_up_threshold=2,
        now=100.0,
        last_busy_at=100.0,
        last_scale_up_at=99.0,
        last_scale_down_at=0.0,
    )
    assert d.action == "scale_up"
    assert d.delta == 2


def test_decide_scale_action_scales_up_with_load_and_respects_cooldown():
    # 1 worker handling 2 concurrent requests (>= threshold 2) -> scale up +1
    d = decide_scale_action(
        [(101, 2)],
        min_workers=1,
        max_workers=6,
        scale_up_threshold=2,
        now=20.0,
        last_busy_at=20.0,
        last_scale_up_at=10.0,
        last_scale_down_at=0.0,
    )
    assert d.action == "scale_up"
    assert d.delta == 1

    # Burst load: 1 worker with 6 in-flight -> scale up capped at +2 per step
    burst = decide_scale_action(
        [(101, 6)],
        min_workers=1,
        max_workers=6,
        scale_up_threshold=2,
        now=20.0,
        last_busy_at=20.0,
        last_scale_up_at=10.0,
        last_scale_down_at=0.0,
    )
    assert burst.action == "scale_up"
    assert burst.delta == 2

    # Inside cooldown window -> hold
    cooldown = decide_scale_action(
        [(101, 4)],
        min_workers=1,
        max_workers=6,
        scale_up_threshold=2,
        now=11.0,
        last_busy_at=11.0,
        last_scale_up_at=10.0,
        last_scale_down_at=0.0,
        scale_up_cooldown=3.0,
    )
    assert cooldown.action == "hold"

    # Already at max_workers -> hold
    capped = decide_scale_action(
        [(101, 5), (102, 5)],
        min_workers=1,
        max_workers=2,
        scale_up_threshold=2,
        now=50.0,
        last_busy_at=50.0,
        last_scale_up_at=10.0,
        last_scale_down_at=0.0,
    )
    assert capped.action == "hold"


def test_decide_scale_action_scales_down_only_after_idle():
    # Idle too briefly -> hold
    d1 = decide_scale_action(
        [(101, 0), (102, 0)],
        min_workers=1,
        max_workers=6,
        scale_up_threshold=2,
        now=50.0,
        last_busy_at=30.0,
        last_scale_up_at=10.0,
        last_scale_down_at=0.0,
        scale_down_idle=60.0,
    )
    assert d1.action == "hold"

    # Idle >= 60s -> retire newest idle worker
    d2 = decide_scale_action(
        [(101, 0), (102, 0)],
        min_workers=1,
        max_workers=6,
        scale_up_threshold=2,
        now=100.0,
        last_busy_at=30.0,
        last_scale_up_at=10.0,
        last_scale_down_at=0.0,
        scale_down_idle=60.0,
    )
    assert d2.action == "scale_down"
    assert d2.target_pid == 102

    # At min_workers -> never scale down further
    d3 = decide_scale_action(
        [(101, 0)],
        min_workers=1,
        max_workers=6,
        scale_up_threshold=2,
        now=200.0,
        last_busy_at=0.0,
        last_scale_up_at=0.0,
        last_scale_down_at=0.0,
        scale_down_idle=60.0,
    )
    assert d3.action == "hold"


def test_load_tracker_publishes_and_clears(tmp_path):
    tracker = LoadTracker(load_dir=tmp_path)
    pid = os.getpid()
    assert read_worker_loads(tmp_path, [pid]) == [(pid, 0)]
    assert tracker.enter() == 1
    assert tracker.enter() == 2
    assert read_worker_loads(tmp_path, [pid]) == [(pid, 2)]
    assert tracker.exit() == 1
    assert tracker.exit() == 0
    assert tracker.exit() == 0
    assert read_worker_loads(tmp_path, [pid]) == [(pid, 0)]


def test_iter_stream_tracks_active_load(tmp_path):
    from app.streaming import iter_stream

    tracker = reset_load_tracker(load_dir=tmp_path)
    pid = os.getpid()

    class FakeResp:
        def __init__(self):
            self.closed = False

        def iter_content(self, _size):
            assert read_worker_loads(tmp_path, [pid]) == [(pid, 1)]
            yield b"chunk-1"

        def close(self):
            self.closed = True

    resp = FakeResp()
    chunks = list(iter_stream(resp))
    assert chunks == [b"chunk-1"]
    assert resp.closed is True
    assert tracker.in_flight == 0
    reset_load_tracker(None)


def test_supervisor_scales_real_workers_on_reuseport(tmp_path):
    if not hasattr(socket, "SO_REUSEPORT"):
        return
    import requests

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    sup = WorkerSupervisor(
        host="127.0.0.1",
        port=port,
        min_workers=1,
        max_workers=3,
        scale_up_in_flight=1,
        scale_down_idle=2.0,
        check_interval=0.2,
        load_dir=tmp_path,
    )

    # Ensure child subprocesses find the `app` package.
    afterlife_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    orig_pp = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = (
        f"{afterlife_root}{os.pathsep}{orig_pp}" if orig_pp else afterlife_root
    )
    th = threading.Thread(target=sup.run, daemon=True)
    th.start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                r = requests.get(f"http://127.0.0.1:{port}/health", timeout=1)
                if r.status_code == 200:
                    break
            except requests.RequestException:
                pass
            time.sleep(0.1)
        else:
            raise AssertionError("supervisor worker did not become healthy")

        assert len(sup._workers) == 1
        worker_pid = sup._workers[0].pid

        # Simulate active load on worker 1 to trigger scale-up.
        (tmp_path / f"{worker_pid}.json").write_text(
            f'{{"pid": {worker_pid}, "in_flight": 2, "updated_at": {time.time()}}}'
        )
        deadline = time.monotonic() + 6.0
        while len(sup._workers) < 2 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert len(sup._workers) >= 2

        # Clear load so supervisor scales back down after idle window.
        for p in list(sup._workers):
            (tmp_path / f"{p.pid}.json").write_text(
                f'{{"pid": {p.pid}, "in_flight": 0, "updated_at": {time.time()}}}'
            )
        deadline = time.monotonic() + 10.0
        while len(sup._workers) > 1 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert len(sup._workers) == 1

        # Remaining worker still serves requests cleanly.
        r = requests.get(f"http://127.0.0.1:{port}/api/v1/playlists/formats", timeout=2)
        assert r.status_code == 200
    finally:
        sup.shutdown()
        th.join(timeout=10)
        if orig_pp:
            os.environ["PYTHONPATH"] = orig_pp
        else:
            os.environ.pop("PYTHONPATH", None)
