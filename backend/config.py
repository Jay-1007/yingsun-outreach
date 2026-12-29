import json
import os
import re
import shutil
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

APP_ROOT = Path(__file__).resolve().parent.parent


def is_cloud_mode() -> bool:
    return os.environ.get("ZHITUO_CLOUD_MODE", "").strip().lower() in ("1", "true", "yes", "on")


def get_cloud_root() -> Path:
    raw = os.environ.get("ZHITUO_CLOUD_ROOT", "").strip()
    p = Path(raw) if raw else (APP_ROOT / "cloud_data")
    p.mkdir(parents=True, exist_ok=True)
    return p


def sanitize_workspace_id(ws_id: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (ws_id or "").strip()).strip("_")
    return clean[:64] or "default"


_current_workspace_var: ContextVar[Optional[str]] = ContextVar("zhituo_workspace", default=None)


def get_current_workspace() -> Optional[str]:
    return _current_workspace_var.get()


def set_current_workspace(ws_id: Optional[str]):
    val = sanitize_workspace_id(ws_id) if ws_id else None
    return _current_workspace_var.set(val)


def reset_current_workspace(token) -> None:
    _current_workspace_var.reset(token)


@contextmanager
def workspace_context(ws_id: Optional[str]):
    tok = set_current_workspace(ws_id)
    try:
        yield
    finally:
        reset_current_workspace(tok)


def _resolve_windows_data_dir() -> Path:
    legacy_base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    legacy_dir = legacy_base / "YingsunPlasticsOutreach"

    env_override = os.environ.get("YINGSUN_DATA_DIR", "").strip()
    preferred = Path(env_override) if env_override else (APP_ROOT / "userdata")

    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        target_dir = preferred
    except Exception:
        legacy_dir.mkdir(parents=True, exist_ok=True)
        return legacy_dir

    # 若新安装盘的 userdata 尚未初始化数据库，而旧默认目录已有历史配置/客户库，则自动平滑迁移过来
    if target_dir.resolve() != legacy_dir.resolve():
        new_db = target_dir / "outreach.db"
        old_db = legacy_dir / "outreach.db"
        if not new_db.exists() and old_db.exists():
            try:
                for item_name in ("outreach.db", "uploads", "exports", "attachments", ".master.key"):
                    src = legacy_dir / item_name
                    dst = target_dir / item_name
                    if src.is_file():
                        shutil.copy2(src, dst)
                    elif src.is_dir():
                        shutil.copytree(src, dst, dirs_exist_ok=True)
            except Exception:
                pass

    return target_dir


if is_cloud_mode():
    DATA_DIR = get_cloud_root() / "workspaces" / "default"
elif sys.platform == "win32":
    DATA_DIR = _resolve_windows_data_dir()
else:
    DATA_DIR = Path(os.environ.get("YINGSUN_DATA_DIR") or (Path.home() / ".yingsun_plastics_outreach_dev"))

ATTACHMENTS_DIR = DATA_DIR / "attachments"
EXPORTS_DIR = DATA_DIR / "exports"
UPLOADS_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "outreach.db"

for _d in (DATA_DIR, ATTACHMENTS_DIR, EXPORTS_DIR, UPLOADS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def get_workspace_dir(ws_id: Optional[str] = None) -> Path:
    if is_cloud_mode():
        wid = sanitize_workspace_id(ws_id or get_current_workspace() or "default")
        base = get_cloud_root() / "workspaces" / wid
        for sub in (base, base / "attachments", base / "exports", base / "uploads"):
            sub.mkdir(parents=True, exist_ok=True)
        return base
    return DATA_DIR


def get_data_dir() -> Path:
    return get_workspace_dir()


def get_db_path() -> Path:
    return get_data_dir() / "outreach.db"


def get_attachments_dir() -> Path:
    d = get_data_dir() / "attachments"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_exports_dir() -> Path:
    d = get_data_dir() / "exports"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_uploads_dir() -> Path:
    d = get_data_dir() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_local_version_info() -> dict:
    ver_file = APP_ROOT / "version.json"
    if ver_file.exists():
        try:
            return json.loads(ver_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": "1.7.0", "app_name": "智拓AI", "changelog": []}


COUNTRY_PROFILES = {
    "德国": {"gl": "de", "hl": "de", "lang": "德语 (Deutsch)", "tz_offset": 1, "domain_hint": ".de"},
    "波兰": {"gl": "pl", "hl": "pl", "lang": "波兰语 (Polski)", "tz_offset": 1, "domain_hint": ".pl"},
    "西班牙": {"gl": "es", "hl": "es", "lang": "西班牙语 (Español)", "tz_offset": 1, "domain_hint": ".es"},
    "墨西哥": {"gl": "mx", "hl": "es", "lang": "拉美西班牙语 (Español)", "tz_offset": -6, "domain_hint": ".mx"},
    "美国": {"gl": "us", "hl": "en", "lang": "美式英语 (English)", "tz_offset": -5, "domain_hint": ".com"},
    "英国": {"gl": "gb", "hl": "en", "lang": "英式英语 (English)", "tz_offset": 0, "domain_hint": ".co.uk"},
    "法国": {"gl": "fr", "hl": "fr", "lang": "法语 (Français)", "tz_offset": 1, "domain_hint": ".fr"},
    "意大利": {"gl": "it", "hl": "it", "lang": "意大利语 (Italiano)", "tz_offset": 1, "domain_hint": ".it"},
    "荷兰": {"gl": "nl", "hl": "nl", "lang": "荷兰语 (Nederlands)", "tz_offset": 1, "domain_hint": ".nl"},
    "巴西": {"gl": "br", "hl": "pt", "lang": "葡萄牙语 (Português)", "tz_offset": -3, "domain_hint": ".com.br"},
    "智利": {"gl": "cl", "hl": "es", "lang": "西班牙语 (Español)", "tz_offset": -4, "domain_hint": ".cl"},
    "哥伦比亚": {"gl": "co", "hl": "es", "lang": "西班牙语 (Español)", "tz_offset": -5, "domain_hint": ".co"},
    "阿根廷": {"gl": "ar", "hl": "es", "lang": "西班牙语 (Español)", "tz_offset": -3, "domain_hint": ".com.ar"},
    "秘鲁": {"gl": "pe", "hl": "es", "lang": "西班牙语 (Español)", "tz_offset": -5, "domain_hint": ".pe"},
    "沙特阿拉伯": {"gl": "sa", "hl": "ar", "lang": "阿拉伯语 (العربية)", "tz_offset": 3, "domain_hint": ".sa"},
    "阿联酋": {"gl": "ae", "hl": "en", "lang": "英语/阿拉伯语商务风", "tz_offset": 4, "domain_hint": ".ae"},
    "澳大利亚": {"gl": "au", "hl": "en", "lang": "英语 (English)", "tz_offset": 10, "domain_hint": ".com.au"},
    "加拿大": {"gl": "ca", "hl": "en", "lang": "英语 (English)", "tz_offset": -5, "domain_hint": ".ca"},
    "俄罗斯": {"gl": "ru", "hl": "ru", "lang": "俄语 (Русский)", "tz_offset": 3, "domain_hint": ".ru"},
    "日本": {"gl": "jp", "hl": "ja", "lang": "日语商务敬语 (日本語)", "tz_offset": 9, "domain_hint": ".jp"},
}
