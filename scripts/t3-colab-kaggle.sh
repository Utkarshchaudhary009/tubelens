#!/usr/bin/env bash
# Restore official Colab + Kaggle CLIs and their credentials on a fresh runner.
# Credentials come only from GitHub secrets via env; never written to cache/artifacts.
# Fail-open: missing secrets or install errors never block `t3 serve`.
set -u

umask 077
BIN_DIR="$HOME/.config/opencode/bin"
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
  printf '%s\n' "$GOOGLE_ADC_JSON" > "$HOME/.config/gcloud/application_default_credentials.json.tmp" &&
    chmod 600 "$HOME/.config/gcloud/application_default_credentials.json.tmp" &&
    mv -f "$HOME/.config/gcloud/application_default_credentials.json.tmp" \
      "$HOME/.config/gcloud/application_default_credentials.json" ||
    echo "::warning::Could not restore Google ADC (fail-open)."
fi
if [ -n "${KAGGLE_API_TOKEN:-}" ]; then
  printf '%s\n' "$KAGGLE_API_TOKEN" > "$HOME/.kaggle/access_token"
  chmod 600 "$HOME/.kaggle/access_token"
fi

# Install official CLIs with pipx (isolated, no PEP 668 conflicts).
PIPX_BIN="$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || true)"
for pair in "google-colab-cli:colab" "kaggle:kaggle"; do
  pkg="${pair%%:*}"
  cmd="${pair##*:}"
  if [ -z "$PIPX_BIN" ] || [ ! -x "$PIPX_BIN/$cmd" ]; then
    pipx install "$pkg" >/dev/null 2>&1 || echo "::warning::pipx install $pkg failed (fail-open)."
  else
    pipx upgrade "$pkg" >/dev/null 2>&1 || echo "::warning::pipx upgrade $pkg failed (fail-open)."
  fi
done
PIPX_BIN="$(pipx environment --value PIPX_BIN_DIR 2>/dev/null || true)"
if [ -n "$PIPX_BIN" ]; then
  for cmd in colab kaggle; do
    [ -x "$PIPX_BIN/$cmd" ] && ln -sf "$PIPX_BIN/$cmd" "$BIN_DIR/$cmd" 2>/dev/null || true
  done
  case ":$PATH:" in
    *":$PIPX_BIN:"*) ;;
    *) echo "$PIPX_BIN" >> "$GITHUB_PATH" 2>/dev/null || true ;;
  esac
fi

# Non-blocking verification (no secrets printed).
if [ -f "$HOME/.config/gcloud/application_default_credentials.json" ] && command -v colab >/dev/null 2>&1; then
  colab --auth=adc sessions 2>&1 | head -5 || echo "::warning::Colab CLI probe failed (fail-open)."
fi
if [ -n "${KAGGLE_API_TOKEN:-}" ] && command -v kaggle >/dev/null 2>&1; then
  kaggle quota 2>&1 | head -5 || echo "::warning::Kaggle CLI probe failed (fail-open)."
fi

exit 0
