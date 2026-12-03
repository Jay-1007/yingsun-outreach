import json
import os
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent

# Windows 独立持久化数据目录 (%LOCALAPPDATA%\YingsunPlasticsOutreach)
if sys.platform == "win32":
    _base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    DATA_DIR = _base / "YingsunPlasticsOutreach"
else:
    DATA_DIR = Path.home() / ".yingsun_plastics_outreach_dev"

ATTACHMENTS_DIR = DATA_DIR / "attachments"
EXPORTS_DIR = DATA_DIR / "exports"
UPLOADS_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "outreach.db"

for _d in (DATA_DIR, ATTACHMENTS_DIR, EXPORTS_DIR, UPLOADS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def get_local_version_info() -> dict:
    ver_file = APP_ROOT / "version.json"
    if ver_file.exists():
        try:
            return json.loads(ver_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": "1.2.0", "app_name": "盈顺塑料家居AI拓客", "changelog": []}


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
