#!/usr/bin/env python3
import json
import os
import stat
import sys
import tempfile


def strip_jsonc(text):
    out = []
    i = 0
    in_str = False
    esc = False
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = "".join(out)
    res = []
    i = 0
    in_str = False
    esc = False
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if in_str:
            res.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            res.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and cleaned[j].isspace():
                j += 1
            if j < n and cleaned[j] in "}]":
                i += 1
                continue
        res.append(ch)
        i += 1
    return "".join(res)


def load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = json.loads(strip_jsonc(raw))
    return data if isinstance(data, dict) else {}


def write_json_atomic(path, data):
    dest_dir = os.path.dirname(path)
    os.makedirs(dest_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".t3-lfm3-", dir=dest_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def configure_opencode(base_url, model, model_ref):
    config_dir = os.path.expanduser("~/.config/opencode")
    json_path = os.path.join(config_dir, "opencode.json")
    jsonc_path = os.path.join(config_dir, "opencode.jsonc")
    paths = []
    if os.path.exists(json_path):
        paths.append(json_path)
    if os.path.exists(jsonc_path):
        paths.append(jsonc_path)
    if not paths:
        paths.append(json_path)

    configs = []
    for config_path in paths:
        if not os.path.exists(config_path):
            configs.append((config_path, {}))
            continue
        try:
            configs.append((config_path, load_json(config_path)))
        except (OSError, ValueError) as exc:
            print(f"::warning::t3-lfm3: could not read/parse {config_path} ({exc}); leaving OpenCode config untouched")
            return False

    existing_models = []
    for _, cfg in configs:
        current_model = cfg.get("model")
        if isinstance(current_model, str) and current_model.strip():
            existing_models.append(current_model.strip())
    has_non_lfm3_model = any(not m.startswith("lfm3/") for m in existing_models)

    for config_path, cfg in configs:
        providers = cfg.get("providers")
        if not isinstance(providers, dict):
            providers = {}
            cfg["providers"] = providers
        provider = providers.get("lfm3")
        if not isinstance(provider, dict):
            provider = {}
            providers["lfm3"] = provider
        provider["name"] = "LFM3 (Tailscale)"
        env_vars = provider.get("env")
        if not isinstance(env_vars, list):
            env_vars = []
        if "OLLAMA_API_KEY" not in env_vars:
            env_vars.append("OLLAMA_API_KEY")
        provider["env"] = env_vars
        provider["package"] = "@opencode/ai/providers/openai-compatible"
        settings = provider.get("settings")
        if not isinstance(settings, dict):
            settings = {}
            provider["settings"] = settings
        settings["baseURL"] = base_url
        settings.pop("apiKey", None)
        models = provider.get("models")
        if not isinstance(models, dict):
            models = {}
            provider["models"] = models
        model_cfg = models.get(model)
        if not isinstance(model_cfg, dict):
            model_cfg = {}
            models[model] = model_cfg
        model_cfg["name"] = "LFM3 Omni 2B"
        model_cfg["capabilities"] = {
            "tools": True,
            "input": ["text", "image"],
            "output": ["text"],
        }
        model_cfg["limit"] = {"context": 32768, "output": 4096}
        current_model = cfg.get("model")
        if isinstance(current_model, str) and current_model.strip():
            if current_model.strip().startswith("lfm3/"):
                cfg["model"] = model_ref
        elif not has_non_lfm3_model:
            cfg["model"] = model_ref
        write_json_atomic(config_path, cfg)
        print(f"t3-lfm3: configured OpenCode provider lfm3 ({model_ref}) in {config_path}")
    return True


def configure_t3_favorite(model_ref):
    settings_path = os.path.expanduser("~/.t3/userdata/settings.json")
    try:
        t3_settings = load_json(settings_path)
        favorites = t3_settings.get("favorites")
        if not isinstance(favorites, list):
            favorites = []
            t3_settings["favorites"] = favorites
        favorite = {"provider": "opencode", "model": model_ref}
        if not any(
            isinstance(f, dict)
            and f.get("provider") == favorite["provider"]
            and f.get("model") == favorite["model"]
            for f in favorites
        ):
            favorites.append(favorite)
        write_json_atomic(settings_path, t3_settings)
        print(f"t3-lfm3: ensured T3 Code favorite {model_ref}")
    except Exception as exc:
        print(f"t3-lfm3: could not update T3 Code settings ({exc}); continuing")


def main():
    if not os.environ.get("OLLAMA_API_KEY", "").strip():
        print("::warning::OLLAMA_API_KEY unset; skipping LFM3 OpenCode provider setup.")
        return 0
    base_url = (os.environ.get("OLLAMA_BASE_URL") or "https://steal-lfm3.tail19675d.ts.net/v1").strip().rstrip("/")
    model = (os.environ.get("OLLAMA_MODEL") or "lfm3-omni-2b").strip() or "lfm3-omni-2b"
    model_ref = f"lfm3/{model}"
    if configure_opencode(base_url, model, model_ref):
        configure_t3_favorite(model_ref)
    return 0


if __name__ == "__main__":
    sys.exit(main())
