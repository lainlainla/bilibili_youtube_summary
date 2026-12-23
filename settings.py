"""Local UI settings and editable prompt/model files."""

import json
import math
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
AGENT_DIR = ROOT / "agent"
LOCAL_FILE = ROOT / "settings.local.json"
OUTPUT_DIR = Path(r"D:\knowledge\bilibili\_summary")


def replace_state_file(temporary, target):
    # Windows can briefly deny replacing a JSON file while another reader closes it.
    for attempt in range(5):
        try:
            return temporary.replace(target)
        except PermissionError as error:
            if os.name != "nt" or getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 4:
                raise
            time.sleep(0.02 * (attempt + 1))


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise ValueError(f"无法读取 {path.name}，请检查文件和 JSON 格式。") from None
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} 的内容必须是 JSON 对象。")
    return value


def default_source():
    bilibili = ROOT.parent / "bilibili"
    try:
        configured = read_json(bilibili / "settings.local.json").get("output_dir")
        if isinstance(configured, str) and configured.strip():
            path = Path(configured).expanduser()
            return str((path if path.is_absolute() else bilibili / path).resolve())
    except ValueError:
        pass
    return str(bilibili / "output")


def load_local():
    config = {"source_dir": default_source(), "api_key": ""}
    if LOCAL_FILE.exists():
        saved = read_json(LOCAL_FILE)
        for name in config:
            if not isinstance(saved.get(name, config[name]), str):
                raise ValueError(f"settings.local.json 中 {name} 必须是字符串。")
            config[name] = saved.get(name, config[name])
    return config


def effective_key(config):
    return config["api_key"].strip() or os.environ.get("DEEPSEEK_API_KEY", "").strip()


def public_local(config):
    return {"source_dir": config["source_dir"], "key_configured": bool(effective_key(config)),
            "output_dir": str(OUTPUT_DIR)}


def save_local(data):
    config = load_local()
    source = data.get("source_dir", config["source_dir"])
    key = data.get("api_key", "")
    if not isinstance(source, str) or not source.strip() or not isinstance(key, str):
        raise ValueError("请填写文字稿目录，API Key 必须为文本。")
    source = Path(source.strip()).expanduser()
    source = (source if source.is_absolute() else ROOT / source).resolve()
    if not source.is_dir():
        raise ValueError("文字稿目录不存在，请检查路径。")
    config["source_dir"] = str(source)
    if data.get("clear_key") is True:
        config["api_key"] = ""
    elif key.strip():
        config["api_key"] = key.strip()
    temporary = LOCAL_FILE.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(LOCAL_FILE)
    finally:
        temporary.unlink(missing_ok=True)
    return config


def load_agent(kind="summary"):
    prompt_files = {"summary": ("system.md", "user.md"), "merge": ("merge_system.md", "merge_user.md"),
                    "profile": ("profile_system.md", "profile_user.md"),
                    "detect": ("detect_system.md", "detect_user.md"),
                    "tags": ("tags_system.md", "tags_user.md"),
                    "merge_reduce": ("merge_reduce_system.md", "merge_reduce_user.md")}
    if kind not in prompt_files:
        raise ValueError("未知的总结任务类型。")
    system_file, user_file = prompt_files[kind]
    config = read_json(AGENT_DIR / "settings.json")
    merge_max_tokens = config.pop("merge_max_tokens", config.get("max_tokens"))
    if type(merge_max_tokens) is not int or not 1 <= merge_max_tokens <= 393216:
        raise ValueError("merge_max_tokens 必须是 1–393216 之间的整数。")
    if kind == "merge":
        config["max_tokens"] = merge_max_tokens
    for name in ("base_url", "model", "thinking"):
        if not isinstance(config.get(name), str) or not config[name].strip():
            raise ValueError(f"agent/settings.json 缺少有效的 {name}。")
    config["base_url"] = config["base_url"].strip().rstrip("/")
    config["model"] = config["model"].strip()
    url = urlsplit(config["base_url"])
    if (url.scheme != "https" or url.hostname != "api.deepseek.com"
            or url.username or url.password or url.query or url.fragment
            or url.port not in (None, 443) or url.path not in ("", "/v1")):
        raise ValueError("Base URL 请使用 https://api.deepseek.com 或其 /v1 地址。")
    if config["thinking"] not in ("enabled", "disabled"):
        raise ValueError("thinking 只能是 enabled 或 disabled。")
    for name, low, high in (("max_tokens", 1, 393216), ("timeout_seconds", 10, 1800),
                            ("max_input_chars", 1, 500000)):
        value = config.get(name)
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} 必须是 {low}–{high} 之间的整数。")
    temperature = config.get("temperature")
    if (type(temperature) not in (int, float) or not math.isfinite(temperature)
            or not 0 <= temperature <= 2):
        raise ValueError("temperature 必须在 0–2 之间。")
    try:
        system = (AGENT_DIR / system_file).read_text(encoding="utf-8-sig").strip()
        user = (AGENT_DIR / user_file).read_text(encoding="utf-8-sig").strip()
    except OSError:
        raise ValueError(f"无法读取 agent/{system_file} 或 agent/{user_file}。") from None
    if not system or "{text}" not in user:
        raise ValueError(f"{system_file} 不能为空，{user_file} 必须包含 {{text}} 占位符。")
    return config, system, user
