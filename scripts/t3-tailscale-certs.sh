#!/usr/bin/env bash
# t3-tailscale-certs.sh — carry encrypted Tailscale TLS certificates and the
# matching ACME account key across ephemeral remote-t3 restarts.
#
# Why: Let's Encrypt enforces a rolling 5-certificate-per-168h limit for the
# exact same hostname (e.g. t3-runner.<tailnet>.ts.net). Without persisting
# /var/lib/tailscale/certs across ephemeral GitHub Actions runners, every boot
# registers a new ACME account and requests a fresh certificate, exhausting the
# quota in a day.
#
# Archives ONLY validated files from /var/lib/tailscale/certs:
#   - acme-account.key.pem (optional, paired with cert to avoid ARI mismatch)
#   - <host>.<tailnet>.ts.net.crt + matching <host>.<tailnet>.ts.net.key
#     (requires at least one valid, non-expired, key-matched pair)
#
# Never persists tailscaled.state, auth keys, node keys, or plaintext certs.
# Only tailscale-certs.tar.enc encrypted with TUNNEL_UPDATE_TOKEN (openssl
# -aes-256-cbc -pbkdf2 -pass env:) leaves the runner.
#
# Usage:
#   scripts/t3-tailscale-certs.sh backup
#     Reads and validates files from TAILSCALE_CERTS_DIR (requires >= 1 valid
#     ts.net cert/key pair with >24h remaining), packages into a tar.gz, and
#     encrypts with TUNNEL_UPDATE_TOKEN
#     -> $GITHUB_WORKSPACE/.tailscale-certs-restore/tailscale-certs.tar.enc
#     + $GITHUB_WORKSPACE/tailscale-certs.tar.enc (artifact copy).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#     Exits 2 when no valid cert/key pair exists (preserving prior backups).
#   scripts/t3-tailscale-certs.sh restore
#     Decrypts, allowlist-validates (rejects path traversal, absolute paths,
#     symlinks, hardlinks, non-files, oversized members, duplicates, expired
#     certs, and mismatched keys), and atomically installs each file back into
#     TAILSCALE_CERTS_DIR (0600 root:root, dir 0700 root:root). Falls back from
#     cache to prior runs' tailscale-certs-enc artifacts. Always exits 0.
#
# Environment:
#   GITHUB_WORKSPACE         required.
#   TUNNEL_UPDATE_TOKEN      openssl passphrase; missing openssl/token = skip.
#   GH_TOKEN                 used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID            skipped during prior-run artifact fallback.
#   TAILSCALE_CERTS_DIR      override cert directory (default /var/lib/tailscale/certs).
#   TAILSCALE_CERTS_USE_SUDO "0" disables sudo (for unprivileged tests; default "1").
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-tailscale-certs: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ENC_NAME="tailscale-certs.tar.enc"
ARTIFACT_NAME="tailscale-certs-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.tailscale-certs-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
CERTS_DIR="${TAILSCALE_CERTS_DIR:-/var/lib/tailscale/certs}"
USE_SUDO="${TAILSCALE_CERTS_USE_SUDO:-1}"
MAX_MEMBER_BYTES=$((64 * 1024))
MAX_TOTAL_BYTES=$((512 * 1024))
MIN_VALID_SECONDS=86400

log() { echo "t3-tailscale-certs: $*"; }
skip() { echo "t3-tailscale-certs: $* (continuing)"; }

run_priv() {
  if [ "$USE_SUDO" = "1" ] && [ "$(id -u)" -ne 0 ]; then
    sudo "$@"
  else
    "$@"
  fi
}

mask_token() {
  if [ "${GITHUB_ACTIONS:-}" = "true" ] && [ -n "${TUNNEL_UPDATE_TOKEN:-}" ]; then
    echo "::add-mask::$TUNNEL_UPDATE_TOKEN"
  fi
}

have_enc_tools() {
  if [ -z "${TUNNEL_UPDATE_TOKEN:-}" ]; then
    skip "TUNNEL_UPDATE_TOKEN not set; skipping $MODE (fail-open)"
    return 1
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    skip "openssl missing; skipping $MODE (fail-open)"
    return 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    skip "python3 missing; skipping $MODE (fail-open)"
    return 1
  fi
  return 0
}

do_backup() {
  mask_token
  have_enc_tools || return 0
  umask 077

  if ! run_priv test -d "$CERTS_DIR" 2>/dev/null; then
    log "no $CERTS_DIR directory found; skipping backup (preserving prior cache/artifact)."
    return 2
  fi

  local tmp enc_tmp rc
  tmp="$(mktemp /tmp/tailscale-certs-save-XXXXXX.tar.gz 2>/dev/null || echo /tmp/tailscale-certs-save.tar.gz)"
  enc_tmp="$(mktemp /tmp/tailscale-certs-enc-XXXXXX.enc 2>/dev/null || echo /tmp/tailscale-certs-enc.enc)"
  rm -f "$tmp" "$enc_tmp"

  rc=0
  run_priv python3 - "$CERTS_DIR" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" "$MIN_VALID_SECONDS" > "$tmp" <<'EOF' || rc=$?
import io, os, re, subprocess, sys, tarfile

certs_dir = sys.argv[1]
max_member = int(sys.argv[2])
max_total = int(sys.argv[3])
min_valid = int(sys.argv[4])

ts_host_re = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.ts\.net"
crt_re = re.compile(rf"^({ts_host_re})\.crt$")
key_re = re.compile(rf"^({ts_host_re})\.key$")
acme_name = "acme-account.key.pem"

def info(msg):
    print(msg, file=sys.stderr)

def safe_read(name):
    path = os.path.join(certs_dir, name)
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    certs_real = os.path.realpath(certs_dir)
    if os.path.realpath(path) != os.path.join(certs_real, name):
        return None
    try:
        with open(path, "rb") as f:
            data = f.read(max_member + 1)
    except OSError:
        return None
    if not data or len(data) > max_member:
        return None
    return data

def valid_cert_and_key(crt_bytes, key_bytes, min_seconds):
    c = subprocess.run(
        ["openssl", "x509", "-noout", "-checkend", str(min_seconds)],
        input=crt_bytes,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if c.returncode != 0:
        return False
    cpub = subprocess.run(
        ["openssl", "x509", "-noout", "-pubkey"],
        input=crt_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    kpub = subprocess.run(
        ["openssl", "pkey", "-pubout"],
        input=key_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if cpub.returncode != 0 or kpub.returncode != 0:
        return False
    return bool(cpub.stdout) and cpub.stdout == kpub.stdout

def valid_private_key(key_bytes):
    r = subprocess.run(
        ["openssl", "pkey", "-noout"],
        input=key_bytes,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return r.returncode == 0

names = sorted(os.listdir(certs_dir))
crts = {}
keys = {}
for name in names:
    m_c = crt_re.match(name)
    if m_c:
        crts[m_c.group(1)] = name
        continue
    m_k = key_re.match(name)
    if m_k:
        keys[m_k.group(1)] = name

entries = []
valid_pairs = 0
total = 0

for host in sorted(set(crts) & set(keys)):
    crt_bytes = safe_read(crts[host])
    key_bytes = safe_read(keys[host])
    if crt_bytes is None or key_bytes is None:
        info(f"warning: skipping unreadable/unsafe cert pair for {host}")
        continue
    if not valid_cert_and_key(crt_bytes, key_bytes, min_valid):
        info(f"warning: skipping expired, invalid, or mismatched cert pair for {host}")
        continue
    if total + len(crt_bytes) + len(key_bytes) > max_total:
        info("Tailscale cert archive exceeds total size limit; aborting save.")
        sys.exit(2)
    entries.append((crts[host], crt_bytes))
    entries.append((keys[host], key_bytes))
    total += len(crt_bytes) + len(key_bytes)
    valid_pairs += 1

if valid_pairs == 0:
    info("No valid Tailscale cert/key pairs found; skipping backup (preserving prior cache/artifact).")
    sys.exit(2)

if acme_name in names:
    acme_bytes = safe_read(acme_name)
    if acme_bytes is not None and valid_private_key(acme_bytes):
        if total + len(acme_bytes) <= max_total:
            entries.append((acme_name, acme_bytes))
            total += len(acme_bytes)
    else:
        info(f"warning: skipping invalid/unreadable {acme_name}")

buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as tf:
    for rel, payload in entries:
        ti = tarfile.TarInfo(name=rel)
        ti.size = len(payload)
        ti.mode = 0o600
        ti.uid = 0
        ti.gid = 0
        ti.mtime = 0
        tf.addfile(ti, io.BytesIO(payload))

sys.stdout.buffer.write(buf.getvalue())
info(f"Packaged {valid_pairs} Tailscale cert/key pair(s) ({len(entries)} file(s)).")
EOF
  if [ "$rc" -ne 0 ]; then
    rm -f "$tmp" "$enc_tmp"
    return "$rc"
  fi
  if [ ! -s "$tmp" ]; then
    log "empty archive; nothing to back up"
    rm -f "$tmp" "$enc_tmp"
    return 2
  fi
  if ! openssl enc -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$tmp" -out "$enc_tmp" 2>/dev/null || [ ! -s "$enc_tmp" ]; then
    skip "openssl encrypt failed; skipping backup (fail-open)"
    rm -f "$tmp" "$enc_tmp"
    return 0
  fi
  rm -f "$tmp"
  chmod 600 "$enc_tmp" 2>/dev/null || true

  if ! mv -f "$enc_tmp" "$ART_ENC" 2>/dev/null || [ ! -s "$ART_ENC" ]; then
    skip "could not write $ART_ENC; skipping backup (fail-open)"
    rm -f "$enc_tmp"
    return 0
  fi
  chmod 600 "$ART_ENC" 2>/dev/null || true
  log "encrypted Tailscale certs -> $ART_ENC"

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "artifact_have=1" >> "$GITHUB_OUTPUT"
  fi
  mkdir -p "$CACHE_DIR" 2>/dev/null || true
  local cache_tmp="$CACHE_ENC.tmp.$$"
  if cp "$ART_ENC" "$cache_tmp" 2>/dev/null && [ -s "$cache_tmp" ]; then
    chmod 600 "$cache_tmp" 2>/dev/null || true
    if mv -f "$cache_tmp" "$CACHE_ENC" 2>/dev/null; then
      chmod 600 "$CACHE_ENC" 2>/dev/null || true
      if [ -n "${GITHUB_OUTPUT:-}" ]; then
        echo "cache_have=1" >> "$GITHUB_OUTPUT"
      fi
    else
      rm -f "$cache_tmp"
      skip "cache-path move failed; artifact backup still uploaded (fail-open)"
    fi
  else
    rm -f "$cache_tmp"
    skip "cache-path copy failed; artifact backup still uploaded (fail-open)"
  fi
  return 0
}

try_restore() {
  local enc="$1" tmp stage
  [ -s "$enc" ] || return 1
  tmp="$(mktemp /tmp/tailscale-certs-restore-XXXXXX.tar.gz 2>/dev/null || echo /tmp/tailscale-certs-restore.tar.gz)"
  stage="$(mktemp -d /tmp/tailscale-certs-stage-XXXXXX 2>/dev/null || echo /tmp/tailscale-certs-stage)"
  rm -f "$tmp"
  chmod 700 "$stage" 2>/dev/null || true

  if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$enc" -out "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
    skip "decrypt failed (wrong token or corrupt backup); skipping candidate"
    rm -rf "$tmp" "$stage"
    return 1
  fi

  if ! python3 - "$tmp" "$stage" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" "$MIN_VALID_SECONDS" <<'EOF'
import os, re, stat, subprocess, sys, tarfile

archive, stage = sys.argv[1], sys.argv[2]
max_member = int(sys.argv[3])
max_total = int(sys.argv[4])
min_valid = int(sys.argv[5])

ts_host_re = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.ts\.net"
crt_re = re.compile(rf"^({ts_host_re})\.crt$")
key_re = re.compile(rf"^({ts_host_re})\.key$")
acme_name = "acme-account.key.pem"

def valid_cert_and_key(crt_bytes, key_bytes, min_seconds):
    c = subprocess.run(
        ["openssl", "x509", "-noout", "-checkend", str(min_seconds)],
        input=crt_bytes,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if c.returncode != 0:
        return False
    cpub = subprocess.run(
        ["openssl", "x509", "-noout", "-pubkey"],
        input=crt_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    kpub = subprocess.run(
        ["openssl", "pkey", "-pubout"],
        input=key_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return cpub.returncode == 0 and kpub.returncode == 0 and bool(cpub.stdout) and cpub.stdout == kpub.stdout

def valid_private_key(key_bytes):
    r = subprocess.run(
        ["openssl", "pkey", "-noout"],
        input=key_bytes,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return r.returncode == 0

try:
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError("empty archive")
        seen = set()
        payloads = {}
        total = 0
        for m in members:
            if m.islnk() or m.issym():
                raise ValueError(f"unsafe link tar entry: {m.name}")
            if not m.isfile():
                raise ValueError(f"unsafe or non-file tar entry: {m.name}")
            if "/" in m.name or "\\" in m.name or m.name.startswith(".") or ".." in m.name:
                raise ValueError(f"unexpected tar entry path: {m.name}")
            if m.name != acme_name and not crt_re.match(m.name) and not key_re.match(m.name):
                raise ValueError(f"unexpected tar entry name: {m.name}")
            if m.name in seen:
                raise ValueError(f"duplicate tar entry: {m.name}")
            seen.add(m.name)
            if m.size <= 0 or m.size > max_member:
                raise ValueError(f"invalid size for {m.name}: {m.size} bytes")
            total += m.size
            if total > max_total:
                raise ValueError("archive exceeds total size limit")
            src = tf.extractfile(m)
            if src is None:
                raise ValueError(f"unreadable tar entry: {m.name}")
            with src:
                payloads[m.name] = src.read()

    crts = {crt_re.match(n).group(1): n for n in payloads if crt_re.match(n)}
    keys = {key_re.match(n).group(1): n for n in payloads if key_re.match(n)}
    if set(crts) != set(keys) or not crts:
        raise ValueError("archive must contain matching .crt and .key pairs")

    for host in sorted(crts):
        if not valid_cert_and_key(payloads[crts[host]], payloads[keys[host]], min_valid):
            raise ValueError(f"expired, invalid, or mismatched cert/key for {host}")

    if acme_name in payloads and not valid_private_key(payloads[acme_name]):
        raise ValueError(f"invalid {acme_name}")

    for name, data in sorted(payloads.items()):
        dest = os.path.join(stage, name)
        with open(dest, "wb") as f:
            f.write(data)
        os.chmod(dest, stat.S_IRUSR | stat.S_IWUSR)
    print(f"Validated {len(crts)} Tailscale cert/key pair(s) ({len(payloads)} file(s)).")
except Exception as exc:
    print(f"Invalid Tailscale certs archive: {exc}")
    sys.exit(1)
EOF
  then
    skip "archive failed validation; discarding candidate"
    rm -rf "$tmp" "$stage"
    return 1
  fi
  rm -f "$tmp"

  local parent_dir
  parent_dir="$(dirname "$CERTS_DIR")"
  if [ "$USE_SUDO" = "1" ] && [ "$(id -u)" -ne 0 ]; then
    run_priv install -d -m 700 -o root -g root "$parent_dir" "$CERTS_DIR" || {
      skip "could not create $CERTS_DIR"
      rm -rf "$stage"
      return 1
    }
  else
    mkdir -p -m 700 "$parent_dir" "$CERTS_DIR" || {
      skip "could not create $CERTS_DIR"
      rm -rf "$stage"
      return 1
    }
    chmod 700 "$CERTS_DIR" 2>/dev/null || true
  fi

  local f base dest tmp_dest restored=0
  for f in "$stage"/*; do
    [ -f "$f" ] || continue
    base="$(basename "$f")"
    dest="$CERTS_DIR/$base"
    if run_priv test -L "$dest" 2>/dev/null; then
      skip "refusing to overwrite symlink destination: $dest"
      rm -rf "$stage"
      return 1
    fi
    tmp_dest="$CERTS_DIR/.restore-${base}.$$"
    if [ "$USE_SUDO" = "1" ] && [ "$(id -u)" -ne 0 ]; then
      run_priv install -m 600 -o root -g root "$f" "$tmp_dest" && run_priv mv -f "$tmp_dest" "$dest" || {
        run_priv rm -f "$tmp_dest" 2>/dev/null || true
        skip "failed to install $dest"
        rm -rf "$stage"
        return 1
      }
    else
      install -m 600 "$f" "$tmp_dest" && mv -f "$tmp_dest" "$dest" || {
        rm -f "$tmp_dest" 2>/dev/null || true
        skip "failed to install $dest"
        rm -rf "$stage"
        return 1
      }
    fi
    log "restored $dest"
    restored=$((restored + 1))
  done
  rm -rf "$stage"
  [ "$restored" -gt 0 ]
}

do_restore() {
  mask_token
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored Tailscale certs from cache"
      return 0
    fi
    skip "cached $ENC_NAME unusable; falling back to prior-run artifact"
    rm -f "$CACHE_ENC"
  fi

  if [ -z "${GH_TOKEN:-}" ]; then
    log "no GH_TOKEN; skipping artifact fallback (fail-open)"
    return 0
  fi
  local ids me id dl_dir
  me="${GITHUB_RUN_ID:-}"
  ids="$(gh run list --workflow remote-t3.yml --limit 10 --json databaseId --jq '.[].databaseId' 2>/dev/null || true)"
  for id in $ids; do
    [ "$id" = "$me" ] && continue
    dl_dir="$(mktemp -d /tmp/tailscale-certs-dl-XXXXXX 2>/dev/null || echo /tmp/tailscale-certs-dl)"
    if gh run download "$id" -n "$ARTIFACT_NAME" -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored Tailscale certs from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id $ARTIFACT_NAME failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable $ARTIFACT_NAME backup found; continuing without cached Tailscale certs (fail-open)"
  return 0
}

case "$MODE" in
  backup) do_backup; RC=$? ;;
  restore) do_restore; RC=0 ;;
  *)
    echo "usage: $0 {backup|restore}" >&2
    exit 2
    ;;
esac
exit "$RC"
