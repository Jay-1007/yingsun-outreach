"""产品图册的多语言版本：一个产品可以存多本，回复客户时按客户的语言自动挑，也可以手动指定。

清单存在 products.catalogs_json，每本 {id, lang, name, file, size}，file 是本空间 uploads 目录里的文件名。
products.catalog_pdf_path / catalog_pdf_name 保留为「默认那本」的副本，旧版程序和旧数据包仍可用。
"""
import json
import re
import secrets
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ai_engine import get_country_profile
from .config import get_uploads_dir
from .database import get_conn
from .migration import resolve_catalog_file

LEGACY_ID = "old"

# 代码: (显示名称, 客户语言里可能出现的写法, 文件名里可能出现的写法)
_LANGS: Dict[str, Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = {
    "en": ("英语", ("英语", "英文", "english"), ("eng",)),
    "es": ("西班牙语", ("西班牙语", "西班牙文", "西语", "español", "espanol", "spanish", "castellano"), ("esp",)),
    "pt": ("葡萄牙语", ("葡萄牙语", "葡萄牙文", "葡语", "português", "portugues", "portuguese"), ("ptbr",)),
    "pl": ("波兰语", ("波兰语", "波兰文", "polski", "polish"), ()),
    "ar": ("阿拉伯语", ("阿拉伯语", "阿拉伯文", "阿语", "العربية", "arabic"), ()),
    "de": ("德语", ("德语", "德文", "deutsch", "german"), ("ger", "deu")),
    "fr": ("法语", ("法语", "法文", "français", "francais", "french"), ("fra",)),
    "it": ("意大利语", ("意大利语", "意大利文", "italiano", "italian"), ()),
    "nl": ("荷兰语", ("荷兰语", "荷兰文", "nederlands", "dutch"), ()),
    "ru": ("俄语", ("俄语", "俄文", "русский", "russian"), ("rus",)),
    "tr": ("土耳其语", ("土耳其语", "土耳其文", "türkçe", "turkce", "turkish"), ()),
    "ro": ("罗马尼亚语", ("罗马尼亚语", "română", "romanian"), ()),
    "cs": ("捷克语", ("捷克语", "čeština", "czech"), ()),
    "hu": ("匈牙利语", ("匈牙利语", "magyar", "hungarian"), ()),
    "el": ("希腊语", ("希腊语", "ελληνικά", "greek"), ()),
    "he": ("希伯来语", ("希伯来语", "עברית", "hebrew"), ()),
    "ja": ("日语", ("日语", "日文", "日本語", "japanese"), ()),
    "ko": ("韩语", ("韩语", "韩文", "한국어", "korean"), ()),
    "vi": ("越南语", ("越南语", "tiếng việt", "vietnamese"), ()),
    "th": ("泰语", ("泰语", "泰文", "ไทย", "thai"), ()),
    "id": ("印尼语", ("印尼语", "印度尼西亚语", "bahasa indonesia", "indonesian"), ()),
    "ms": ("马来语", ("马来语", "bahasa melayu", "malay"), ()),
    "zh-hant": ("繁体中文", ("繁体", "繁體", "traditional chinese"), ("cht",)),
    "zh": ("简体中文", ("简体", "中文", "chinese"), ("chs",)),
}


def lang_name(code: str) -> str:
    return _LANGS[code][0] if code in _LANGS else ""


def lang_options() -> List[Dict[str, str]]:
    return [{"code": c, "name": v[0]} for c, v in _LANGS.items()]


def lang_code(text: str) -> str:
    """把「拉美西班牙语 (Español)」「英语/阿拉伯语商务风」这类写法统一成代码；写了几种时取最先出现的"""
    low = (text or "").strip().lower()
    hits = []
    for code, (_, words, _m) in _LANGS.items():
        for w in words:
            # 英文写法按整词匹配，免得把 polished 认成 polish
            m = re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", low) if w.isascii() else re.search(re.escape(w), low)
            if m:
                hits.append((m.start(), code))
    return min(hits, key=lambda h: h[0])[1] if hits else ""


def guess_lang_from_filename(filename: str) -> str:
    """只认明确的语言标记，拿不准就返回空，交给 AI 看内容或由用户选"""
    stem = Path(filename or "").stem
    by_word = lang_code(stem)
    if by_word:
        return by_word
    tokens = [t for t in re.split(r"[^0-9A-Za-z]+", stem) if t]
    shouting = stem.upper() == stem  # 整个文件名都是大写时，DE、EN 多半是普通单词
    for i, tok in enumerate(tokens):
        low = tok.lower()
        for code, (_, _w, marks) in _LANGS.items():
            if low in marks:
                return code
            # 两个字母的代码容易和普通单词撞（catalogo de productos），只认大写或放在末尾的
            if low == code and i > 0 and (i == len(tokens) - 1 or (tok.isupper() and not shouting)):
                return code
    return ""


def list_catalogs(prod: Dict[str, Any]) -> List[Dict[str, Any]]:
    """一个产品的全部图册，旧在前、新在后。升级前只有一本的，语言按文件名认，认不出就算没标"""
    try:
        raw = json.loads(prod.get("catalogs_json") or "null")
    except (TypeError, ValueError):
        raw = None
    if isinstance(raw, list):
        out = []
        for c in raw:
            # 清单可能来自别人给的数据包：只认本程序生成的编号，冒用 LEGACY_ID 会绕过目录限制
            if isinstance(c, dict) and re.fullmatch(r"[0-9a-f]{16}", str(c.get("id") or "")) and c.get("file"):
                code = str(c.get("lang") or "")
                out.append({
                    "id": str(c["id"]),
                    "lang": code if code in _LANGS else "",
                    "name": str(c.get("name") or "catalog.pdf"),
                    "file": str(c["file"]),
                    "size": c["size"] if isinstance(c.get("size"), int) else 0,
                })
        return out
    path = (prod.get("catalog_pdf_path") or "").strip()
    if not path:
        return []
    real = resolve_catalog_file(path)
    name = prod.get("catalog_pdf_name") or Path(path).name
    return [{
        "id": LEGACY_ID, "lang": guess_lang_from_filename(name), "name": name,
        "file": path, "size": real.stat().st_size if real else 0,
    }]


def catalog_path(entry: Dict[str, Any]) -> Optional[Path]:
    """图册的真实文件。只有升级前的旧记录才允许放在 uploads 之外（见 resolve_catalog_file）"""
    return resolve_catalog_file(entry["file"], strict=entry["id"] != LEGACY_ID)


def public_view(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": entry["id"], "lang": entry["lang"], "lang_name": lang_name(entry["lang"]),
        "name": entry["name"], "size": entry["size"], "missing": catalog_path(entry) is None,
    }


def wanted_lang(lead: Dict[str, Any]) -> str:
    """和给这位客户写信用的语言保持一致；没有记录时按所在国家"""
    return lang_code(lead.get("language") or "") or lang_code(get_country_profile(lead.get("country") or "").get("lang") or "")


def pick_catalog(entries: List[Dict[str, Any]], lead: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
    """返回（该发哪本, 语言是否对得上）。没有对应语言时依次用英语版、没标语言的、最早那本"""
    usable = [c for c in entries if catalog_path(c) is not None]
    if not usable:
        return None, False
    newest: Dict[str, Dict[str, Any]] = {c["lang"]: c for c in usable}  # 同一种语言有几本时用最新的
    want = wanted_lang(lead)
    near = {"zh": "zh-hant", "zh-hant": "zh"}.get(want, "")
    for code in (want, near):
        if code and code in newest:
            return newest[code], True
    return newest.get("en") or newest.get("") or usable[0], False


def _load(conn, prod_id: int) -> Dict[str, Any]:
    row = conn.execute("SELECT id, catalogs_json, catalog_pdf_path, catalog_pdf_name FROM products WHERE id = ?", (prod_id,)).fetchone()
    if not row:
        raise LookupError("产品不存在")
    return dict(row)


def _save(conn, prod_id: int, entries: List[Dict[str, Any]]) -> None:
    default = next((c for c in reversed(entries) if c["lang"] in ("en", "")), entries[0] if entries else None)
    path = catalog_path(default) if default else None
    conn.execute(
        "UPDATE products SET catalogs_json = ?, catalog_pdf_path = ?, catalog_pdf_name = ? WHERE id = ?",
        (json.dumps(entries, ensure_ascii=False), str(path or ""), default["name"] if default else "", prod_id),
    )


def add_catalog(prod_id: int, source: Path, name: str, lang: str = "") -> Dict[str, Any]:
    """把已经收完的文件移进 uploads 并登记"""
    cid = secrets.token_hex(8)
    target = get_uploads_dir() / f"catalog_p{prod_id}_{cid}_{name}"
    entry = {"id": cid, "lang": lang if lang in _LANGS else guess_lang_from_filename(name), "name": name, "file": target.name, "size": source.stat().st_size}
    with get_conn() as conn:
        entries = _adopt_legacy(prod_id, list_catalogs(_load(conn, prod_id)))
        shutil.move(str(source), str(target))
        _save(conn, prod_id, entries + [entry])
    return entry


def _adopt_legacy(prod_id: int, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """升级前那本可能放在旧安装目录里，写进新清单前先收到 uploads，以后都只认 uploads 里的文件"""
    uploads = get_uploads_dir().resolve()
    for c in entries:
        if c["id"] != LEGACY_ID:
            continue
        real = catalog_path(c)
        c["id"] = secrets.token_hex(8)
        if real is not None and uploads not in real.parents:
            target = uploads / f"catalog_p{prod_id}_{c['id']}_{real.name}"
            shutil.copy2(str(real), str(target))
            real = target
        if real is not None:
            c["file"] = real.relative_to(uploads).as_posix()
    return entries


def set_catalog_lang(prod_id: int, cid: str, lang: str) -> Dict[str, Any]:
    if lang and lang not in _LANGS:
        raise ValueError("没有这种语言")
    with get_conn() as conn:
        entries = list_catalogs(_load(conn, prod_id))
        i = _index(entries, cid)
        entries = _adopt_legacy(prod_id, entries)
        entries[i]["lang"] = lang
        _save(conn, prod_id, entries)
    return entries[i]


def remove_catalog(prod_id: int, cid: str) -> Dict[str, Any]:
    with get_conn() as conn:
        entries = list_catalogs(_load(conn, prod_id))
        gone = entries.pop(_index(entries, cid))
        path = catalog_path(gone)
        _save(conn, prod_id, _adopt_legacy(prod_id, entries))
        in_use = {c["file"] for r in conn.execute("SELECT * FROM products").fetchall() for c in list_catalogs(dict(r))}
    if path is not None and get_uploads_dir().resolve() in path.parents and not {path.name, str(path)} & in_use:
        path.unlink(missing_ok=True)
    return gone


def _index(entries: List[Dict[str, Any]], cid: str) -> int:
    for i, c in enumerate(entries):
        if c["id"] == cid:
            return i
    raise LookupError("这本图册已经不在了，请刷新后再试")


def get_catalog(prod: Dict[str, Any], cid: str) -> Dict[str, Any]:
    entries = list_catalogs(prod)
    return entries[_index(entries, cid)]
