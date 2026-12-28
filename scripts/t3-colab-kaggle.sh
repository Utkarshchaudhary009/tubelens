#!/usr/bin/env bash
# Bootstrap Colab MCP/CLI (ADC) + Kaggle CLI on an ephemeral remote-t3 runner.
# Credentials come only from GitHub secrets via env; never written to cache/artifacts.
# Fail-open: missing secrets or install errors never block `t3 serve`.
set -u

umask 077
BIN_DIR="$HOME/.config/opencode/bin"
WORKSPACE="${GITHUB_WORKSPACE:-$PWD}"
mkdir -p "$BIN_DIR" "$HOME/.config/gcloud" "$HOME/.kaggle" 2>/dev/null || exit 0

if [ -n "${KAGGLE_API_TOKEN:-}" ]; then
  echo "::add-mask::$KAGGLE_API_TOKEN"
fi

if [ -n "${GOOGLE_ADC_JSON:-}" ]; then
  python3 -c '
import json, os
d = json.loads(os.environ["GOOGLE_ADC_JSON"])
for k in ("refresh_token", "client_secret", "access_token"):
    if d.get(k):
        print(f"::add-mask::{d[k]}")
' 2>/dev/null || true

  # Atomic write so a concurrent process never sees a partial ADC file.
  printf '%s\n' "$GOOGLE_ADC_JSON" > "$HOME/.config/gcloud/application_default_credentials.json.tmp" &&
    chmod 600 "$HOME/.config/gcloud/application_default_credentials.json.tmp" &&
    mv -f "$HOME/.config/gcloud/application_default_credentials.json.tmp" \
      "$HOME/.config/gcloud/application_default_credentials.json" ||
    echo "::warning::Could not restore Google ADC (fail-open)."
fi

# Install the Colab MCP proxy + CLI from the checkout into the global bin dir
# referenced by ~/.config/opencode/opencode.json.
for f in colab_mcp.py colab-mcp-proxy.py colab-cli.py; do
  cp "$WORKSPACE/scripts/$f" "$BIN_DIR/$f" 2>/dev/null || {
    echo "::warning::Could not install $f (fail-open)."
    exit 0
  }
  chmod 700 "$BIN_DIR/$f"
done
ln -sf "$BIN_DIR/colab-cli.py" "$BIN_DIR/colab" 2>/dev/null || true

# Ensure the local colab MCP server is registered in the global OpenCode config
# (which is restored from encrypted cache at the start of each run).
python3 - "$BIN_DIR/colab-mcp-proxy.py" <<'PY' 2>/dev/null || true
import json, sys
from pathlib import Path
p = Path.home() / ".config/opencode/opencode.json"
cfg = json.loads(p.read_text()) if p.exists() else {}
cfg.setdefault("$schema", "https://opencode.ai/config.json")
mcp = cfg.setdefault("mcp", {})
mcp["colab"] = {
    "type": "local",
    "enabled": True,
    "command": ["python3", sys.argv[1]],
    "timeout": 600000,
}
# Disable the remote OAuth variant; it needs clientId/clientSecret env vars.
if isinstance(mcp.get("google-colab"), dict):
    mcp["google-colab"]["enabled"] = False
p.write_text(json.dumps(cfg, indent=2) + "\n")
PY

# Kaggle CLI (pipx; ~/.local/bin and pipx bin dir are also added to GITHUB_PATH).
if [ -n "${KAGGLE_API_TOKEN:-}" ]; then
  printf '%s\n' "$KAGGLE_API_TOKEN" > "$HOME/.kaggle/access_token"
  chmod 600 "$HOME/.kaggle/access_token"
fi
PIPX_BIN="$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || true)"
if [ ! -x "${PIPX_BIN:-/nonexistent}/kaggle" ] && ! command -v kaggle >/dev/null 2>&1; then
  pipx install kaggle >/dev/null 2>&1 || echo "::warning::pipx install kaggle failed (fail-open)."
fi
if [ -n "$PIPX_BIN" ] && [ -x "$PIPX_BIN/kaggle" ]; then
  ln -sf "$PIPX_BIN/kaggle" "$BIN_DIR/kaggle" 2>/dev/null || true
  case ":$PATH:" in
    *":$PIPX_BIN:"*) ;;
    *) echo "$PIPX_BIN" >> "$GITHUB_PATH" 2>/dev/null || true ;;
  esac
fi

# Non-blocking verification (no secrets printed).
if [ -f "$HOME/.config/gcloud/application_default_credentials.json" ]; then
  "$BIN_DIR/colab" subscription 2>&1 | head -5 || echo "::warning::Colab MCP probe failed (fail-open)."
fi
if [ -n "${KAGGLE_API_TOKEN:-}" ] && command -v kaggle >/dev/null 2>&1; then
  kaggle quota 2>&1 | head -5 || echo "::warning::Kaggle CLI probe failed (fail-open)."
fi

exit 0
