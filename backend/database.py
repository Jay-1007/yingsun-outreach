import json
import re
import sqlite3
import unicodedata
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

from .config import get_current_workspace, get_db_path, get_workspace_dir, is_cloud_mode
from .crypto_store import decrypt_secret, encrypt_secret, is_masked_placeholder, mask_secret

_db_locks_guard = threading.Lock()
_db_locks: Dict[str, threading.RLock] = {}
SECRET_SETTING_KEYS = {"gemini_api_key", "serper_api_key"}


def _get_db_lock(db_path_str: str) -> threading.RLock:
    with _db_locks_guard:
        lk = _db_locks.get(db_path_str)
        if lk is None:
            lk = threading.RLock()
            _db_locks[db_path_str] = lk
        return lk


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


@contextmanager
def get_conn():
    db_file = get_db_path()
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_str = str(db_file)
    with _get_db_lock(db_str):
        conn = sqlite3.connect(db_str, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return dict(row)


def rows_to_list(rows: List[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, definition: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                brand_name TEXT DEFAULT '',
                own_website TEXT DEFAULT '',
                contact_whatsapp TEXT DEFAULT '',
                catalog_pdf_path TEXT DEFAULT '',
                catalog_pdf_name TEXT DEFAULT '',
                category_en TEXT DEFAULT '',
                selling_points TEXT DEFAULT '',
                target_countries TEXT DEFAULT '[]',
                hook_strategy TEXT DEFAULT '',
                sender_signature TEXT DEFAULT '',
                exclude_keywords TEXT DEFAULT '',
                followup_days INTEGER DEFAULT 5,
                max_followups INTEGER DEFAULT 1,
                is_active INTEGER DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mail_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                app_password TEXT NOT NULL,
                display_name TEXT DEFAULT '',
                sender_person_name TEXT DEFAULT 'Jay',
                sender_title TEXT DEFAULT 'Export Manager',
                product_id INTEGER DEFAULT 0,
                smtp_host TEXT DEFAULT 'smtp.gmail.com',
                smtp_port INTEGER DEFAULT 465,
                imap_host TEXT DEFAULT 'imap.gmail.com',
                imap_port INTEGER DEFAULT 993,
                daily_limit INTEGER DEFAULT 15,
                min_interval_min INTEGER DEFAULT 12,
                max_interval_min INTEGER DEFAULT 25,
                sent_today INTEGER DEFAULT 0,
                sent_date TEXT DEFAULT '',
                last_sent_at TEXT DEFAULT '',
                last_imap_check_at TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1,
                status_note TEXT DEFAULT '正常待命',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS search_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                mode TEXT NOT NULL,
                user_prompt TEXT NOT NULL,
                queries_json TEXT DEFAULT '[]',
                completed_queries INTEGER DEFAULT 0,
                total_queries INTEGER DEFAULT 0,
                found_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS customs_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                total_rows INTEGER DEFAULT 0,
                unique_companies INTEGER DEFAULT 0,
                processed_count INTEGER DEFAULT 0,
                filtered_invalid INTEGER DEFAULT 0,
                valid_email_count INTEGER DEFAULT 0,
                grade_a_count INTEGER DEFAULT 0,
                status TEXT DEFAULT 'processing',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                batch_id INTEGER DEFAULT 0,
                company_name TEXT NOT NULL,
                domain TEXT DEFAULT '',
                website TEXT DEFAULT '',
                country TEXT DEFAULT '',
                language TEXT DEFAULT '',
                source TEXT DEFAULT 'google_web',
                raw_snippet TEXT DEFAULT '',
                site_summary TEXT DEFAULT '',
                email TEXT DEFAULT '',
                email_role TEXT DEFAULT 'general',
                all_emails TEXT DEFAULT '[]',
                phone_whatsapp TEXT DEFAULT '',
                contact_person TEXT DEFAULT '',
                mx_valid INTEGER DEFAULT 0,
                grade TEXT DEFAULT 'PENDING',
                score INTEGER DEFAULT 0,
                grade_reason TEXT DEFAULT '',
                outreach_angle TEXT DEFAULT 'direct_pitch',
                subject TEXT DEFAULT '',
                body_foreign TEXT DEFAULT '',
                subject_cn TEXT DEFAULT '',
                body_cn TEXT DEFAULT '',
                followup_body_foreign TEXT DEFAULT '',
                followup_body_cn TEXT DEFAULT '',
                status TEXT DEFAULT 'discovered',
                assigned_account_id INTEGER DEFAULT 0,
                first_message_id TEXT DEFAULT '',
                last_sent_at TEXT DEFAULT '',
                next_action_at TEXT DEFAULT '',
                followup_count INTEGER DEFAULT 0,
                replied_at TEXT DEFAULT '',
                reply_intent TEXT DEFAULT '',
                unread_reply INTEGER DEFAULT 0,
                manual_tier TEXT DEFAULT '',
                manual_note TEXT DEFAULT '',
                reply_handled INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_leads_domain ON leads(domain);
            CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
            CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
            CREATE INDEX IF NOT EXISTS idx_leads_product ON leads(product_id);

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER NOT NULL,
                account_id INTEGER DEFAULT 0,
                direction TEXT NOT NULL,
                sender TEXT DEFAULT '',
                recipient TEXT DEFAULT '',
                subject TEXT DEFAULT '',
                body_original TEXT DEFAULT '',
                body_cn TEXT DEFAULT '',
                ai_draft_subject TEXT DEFAULT '',
                ai_draft_reply TEXT DEFAULT '',
                ai_draft_reply_cn TEXT DEFAULT '',
                intent TEXT DEFAULT '',
                extracted_referral_email TEXT DEFAULT '',
                extracted_referral_name TEXT DEFAULT '',
                attachments_json TEXT DEFAULT '[]',
                message_id_header TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_messages_lead ON messages(lead_id);
            CREATE INDEX IF NOT EXISTS idx_messages_lead_id_desc ON messages(lead_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_messages_dir_created ON messages(direction, created_at);

            CREATE TABLE IF NOT EXISTS send_journal (
                lead_id INTEGER PRIMARY KEY,
                account_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                stage TEXT NOT NULL,
                message_id TEXT DEFAULT '',
                boot_id TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT DEFAULT 'info',
                tag TEXT DEFAULT '系统',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

        # 全空白洁净设置（云端默认直连 Google 与 gemini-4-helium）
        default_settings = {
            "gemini_api_key": "",
            "gemini_proxy": "direct" if is_cloud_mode() else "",
            "primary_model": "gemini-4-helium" if is_cloud_mode() else "gemini-4-hydrogen",
            "fallback_model": "gemini-3.8-flash",
            "ai_interval_seconds": "4" if is_cloud_mode() else "13",
            "serper_api_key": "",
            "autopilot_enabled": "0",
            "auto_send_b_grade": "1",
            "prevent_sleep": "0" if is_cloud_mode() else "1",
            "respect_timezone": "1",
            "webhook_type": "feishu",
            "webhook_url": "",
            "update_manifest_url": "https://raw.githubusercontent.com/Jay-1007/yingsun-outreach/main/version.json",
        }
        for k, v in default_settings.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (k, v),
            )

        # 自动将历史存量明文密钥与邮箱密码原地升级为本机加密密文落盘
        _ensure_column(conn, "products", "catalogs_json", "TEXT DEFAULT ''")
        _ensure_column(conn, "leads", "manual_tier", "TEXT DEFAULT ''")
        _ensure_column(conn, "leads", "manual_note", "TEXT DEFAULT ''")
        _ensure_column(conn, "leads", "reply_handled", "INTEGER DEFAULT 0")
        # 单个客户处理失败的次数与下次重试时间：避免一家出错卡住整条队列
        _ensure_column(conn, "leads", "fail_count", "INTEGER DEFAULT 0")
        _ensure_column(conn, "leads", "retry_after", "TEXT DEFAULT ''")
        _ensure_column(conn, "messages", "ai_draft_subject", "TEXT DEFAULT ''")
        _ensure_column(conn, "messages", "ai_draft_reply_cn", "TEXT DEFAULT ''")
        _ensure_column(conn, "messages", "extracted_referral_name", "TEXT DEFAULT ''")

        for sk in SECRET_SETTING_KEYS:
            r = conn.execute("SELECT value FROM settings WHERE key = ?", (sk,)).fetchone()
            if r and r["value"] and not r["value"].startswith("enc:v1:"):
                conn.execute("UPDATE settings SET value = ? WHERE key = ?", (encrypt_secret(r["value"]), sk))

        acc_rows = conn.execute("SELECT id, app_password FROM mail_accounts").fetchall()
        for ar in acc_rows:
            if ar["app_password"] and not ar["app_password"].startswith("enc:v1:"):
                conn.execute(
                    "UPDATE mail_accounts SET app_password = ? WHERE id = ?",
                    (encrypt_secret(ar["app_password"]), ar["id"]),
                )

        cnt = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
        if cnt == 0:
            if is_cloud_mode():
                # 云端多租户新工作空间默认采用通用全行业空白模板，客户上传产品图册或填官网后自动提取卖点
                conn.execute(
                    """
                    INSERT INTO products (
                        name, brand_name, own_website, contact_whatsapp, category_en,
                        selling_points, target_countries, hook_strategy, sender_signature,
                        exclude_keywords, followup_days, max_followups, is_active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        "主营外贸产品",
                        "Your Company Name",
                        "",
                        "",
                        "",
                        "请打开左侧「产品资料」，上传您的产品 PDF 图册或填入官网网址，AI 将自动提炼核心卖点与海外品类词。",
                        json.dumps(["美国", "德国", "波兰", "巴西", "墨西哥", "英国"], ensure_ascii=False),
                        "纯文本短邮件：采购/老板邮箱直推源头工厂核心优势并询问是否发送最新产品目录；销售/同事邮箱采用3句话礼貌请求引荐采购负责人。",
                        "{SENDER_NAME} | {SENDER_TITLE}\nYour Company Name",
                        "alibaba,aliexpress,amazon,temu,yiwu,china,+86",
                        5,
                        1,
                        now_str(),
                    ),
                )
            else:
                # Windows 专版：仅预置【塑料家居 (Yingsun Plastics)】唯一主营专线！
                yingsun_points = (
                    "1. 主营全系列塑料家居用品：带轮收纳箱/透明直角收纳箱、食品级密封PP保鲜盒/沥水保鲜盒、家用与商用塑料垃圾桶、塑料盆桶、收纳篮、医药箱及橱柜整理器皿；\n"
                    "2. 全新食品级环保 PP/PET 原料，模具规格齐全支持颜色与贴牌 OEM 定制，套叠式紧凑装箱设计大幅节省海运整柜体积成本；\n"
                    "3. 备有最新塑料家居全系产品 PDF 目录与 FOB 批发阶梯报价单。"
                )
                yingsun_sig = (
                    "{SENDER_NAME} | {SENDER_TITLE}\n"
                    "Yingsun Plastics (Linyi Yingshun Household & Storage)\n"
                    "Web: yingsunplastics.com | WhatsApp: +86-17662927667"
                )
                conn.execute(
                    """
                    INSERT INTO products (
                        name, brand_name, own_website, contact_whatsapp, category_en,
                        selling_points, target_countries, hook_strategy, sender_signature,
                        exclude_keywords, followup_days, max_followups, is_active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        "塑料家居",
                        "Yingsun Plastics",
                        "www.yingsunplastics.com",
                        "+86-17662927667",
                        "Plastic Storage Boxes, Food Storage Containers, Plastic Trash Cans, Household Organizers, Basins & Baskets",
                        yingsun_points,
                        json.dumps(["巴西", "墨西哥", "智利", "德国", "波兰", "美国"], ensure_ascii=False),
                        "纯文本短邮件：采购/老板邮箱直推收纳与保鲜盒优势并询问是否发送最新PDF目录与报价；销售/同事邮箱采用3句话礼貌请求引荐采购负责人。",
                        yingsun_sig,
                        "alibaba,aliexpress,amazon,temu,yiwu,taizhou,ningbo,linyi,china,+86",
                        5,
                        1,
                        now_str(),
                    ),
                )


def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        val = row["value"]
        if key in SECRET_SETTING_KEYS:
            return decrypt_secret(val)
        return val


def get_all_settings(masked_for_ui: bool = False) -> Dict[str, str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        out: Dict[str, str] = {}
        for r in rows:
            k, v = r["key"], r["value"]
            if k in SECRET_SETTING_KEYS:
                plain = decrypt_secret(v)
                out[k] = mask_secret(plain) if masked_for_ui else plain
            else:
                out[k] = v
        return out


def update_settings(data: Dict[str, Any]) -> None:
    with get_conn() as conn:
        for k, v in data.items():
            key_s = str(k)
            val_s = "" if v is None else str(v).strip()
            if key_s in SECRET_SETTING_KEYS:
                if is_masked_placeholder(val_s):
                    # 前端回传的是未改动的星号掩码，保留原密文不覆盖
                    continue
                val_s = encrypt_secret(val_s) if val_s else ""
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key_s, val_s),
            )


def add_log(tag: str, message: str, level: str = "info") -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO activity_logs (level, tag, message, created_at) VALUES (?, ?, ?, ?)",
            (level, tag, message, now_str()),
        )
        conn.execute(
            "DELETE FROM activity_logs WHERE id NOT IN (SELECT id FROM activity_logs ORDER BY id DESC LIMIT 500)"
        )


def get_active_product() -> Dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM products WHERE is_active = 1 LIMIT 1").fetchone()
        if not row:
            row = conn.execute("SELECT * FROM products ORDER BY id ASC LIMIT 1").fetchone()
        d = row_to_dict(row) or {}
        try:
            d["target_countries_list"] = json.loads(d.get("target_countries") or "[]")
        except Exception:
            d["target_countries_list"] = []
        return d


PUBLIC_FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.com.br", "hotmail.com", "outlook.com",
    "live.com", "icloud.com", "aol.com", "uol.com.br", "bol.com.br", "terra.com.br",
    "ig.com.br", "globo.com", "r7.com", "wp.pl", "onet.pl", "interia.pl", "o2.pl",
    "gmx.de", "web.de", "t-online.de", "orange.fr", "wanadoo.fr", "libero.it", "mail.ru", "yandex.ru",
}


MULTI_PART_TLDS = {
    "com.br", "org.br", "net.br", "ind.br", "com.mx", "com.sa", "com.ar",
    "com.co", "com.tr", "com.au", "com.pl", "com.cn", "co.uk", "co.za", "co.jp",
}


# 国家后缀下的二级公共后缀（co.kr、com.eg…）：它们不是公司域名，前面再加一段才是一家公司
SECOND_LEVEL_LABELS = {
    "ac", "biz", "co", "com", "edu", "gob", "gov", "ind", "info", "ltd", "ne", "net", "nom", "or", "org", "plc", "web",
}
# 公共邮箱品牌：覆盖 hotmail.fr、yahoo.es、outlook.com.br 等各国后缀
WEBMAIL_BRANDS = {
    "126", "163", "abv", "aol", "bigpond", "bk", "daum", "free", "gmail", "gmx", "googlemail", "hanmail", "hotmail",
    "icloud", "inbox", "laposte", "live", "mail", "me", "msn", "naver", "op", "outlook", "proton", "protonmail", "qq",
    "rambler", "rediffmail", "seznam", "sfr", "yahoo", "yandex", "ymail", "zoho",
}


def extract_registrable_domain(domain: str) -> str:
    """提取可注册主根域名（如 shop.plastrio.com.br -> plastrio.com.br，b2b.wuerth.de -> wuerth.de，www.beta.co.kr -> beta.co.kr）"""
    dom = (domain or "").strip().lower().strip(".")
    if dom.startswith("www."):
        dom = dom[4:]
    parts = [p for p in dom.split(".") if p]
    if len(parts) <= 2:
        return ".".join(parts)
    last_two = f"{parts[-2]}.{parts[-1]}"
    if last_two in MULTI_PART_TLDS or (parts[-2] in SECOND_LEVEL_LABELS and len(parts[-1]) == 2):
        return ".".join(parts[-3:])
    return last_two


def is_public_mail_domain(mail_domain: str) -> bool:
    """gmail.com、hotmail.es、outlook.com.br 等人人可注册的公共邮箱：后缀相同不代表同一家公司"""
    dom = (mail_domain or "").strip().lower()
    if dom in PUBLIC_FREE_MAIL_DOMAINS:
        return True
    return extract_registrable_domain(dom).split(".")[0] in WEBMAIL_BRANDS


# 搜索结果标题常被截成「Contact Us」「Início」这类栏目名，不是公司名，不能拿来判重
_GENERIC_PAGE_TITLES = {
    "homepage", "homepages", "contact", "contactus", "contato", "contacto", "kontakt", "aboutus", "about", "sobre",
    "sobrenos", "nosotros", "quienessomos", "quemsomos", "inicio", "startseite", "accueil", "products", "produtos",
    "productos", "produkte", "catalog", "catalogo", "wholesale", "atacado", "mayoreo", "hurtownia", "impressum",
    "onas", "welcome", "bienvenido", "bienvenidos", "official", "officialwebsite", "onlineshop", "onlinestore",
}


def _normalize_company_key(company_name: str) -> str:
    s = (company_name or "").strip().lower()
    s = re.sub(r"\b(ltda|s\.?a\.?|s/a|llc|inc|corp|ltd|gmbh|eireli|me|epp|co\.?|sp\.?\s*z\s*o\.?o\.?)\b", " ", s)
    s = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)
    return s


def check_company_peer_collision(domain: str = "", email_addr: str = "") -> Optional[str]:
    """
    同公司独立业务员之间的「隐形防撞单保护」：
    仅在云端多租户模式且属于同一非空 company_group 时生效；
    后台只静默核对域名/邮箱指纹，命中后仅返回脱敏提示，绝不泄露其他业务员的任何客户名称、回信、邮箱或报价！
    """
    if not is_cloud_mode():
        return None
    cur_ws = get_current_workspace()
    if not cur_ws:
        return None
    from .auth import list_peer_workspace_ids_in_same_group

    peers = list_peer_workspace_ids_in_same_group(cur_ws)
    if not peers:
        return None

    clean_dom = (domain or "").strip().lower()
    reg_dom = extract_registrable_domain(clean_dom) if clean_dom else ""
    em = (email_addr or "").strip().lower()
    _, _, mail_dom = em.partition("@") if "@" in em else ("", "", "")
    if not reg_dom and not em:
        return None

    for p_ws in peers:
        peer_db = get_workspace_dir(p_ws) / "outreach.db"
        if not peer_db.is_file():
            continue
        conn = None
        try:
            conn = sqlite3.connect(f"file:{peer_db}?mode=ro", uri=True, timeout=5.0)
            if em:
                hit = conn.execute(
                    "SELECT 1 FROM leads WHERE lower(email) = ? AND status != 'filtered' LIMIT 1",
                    (em,),
                ).fetchone()
                if hit:
                    return "公司防撞单保护：该买家邮箱已由本司其他通道建档跟进，为防撞单已自动跳过"
                hit_m = conn.execute(
                    "SELECT 1 FROM messages WHERE direction = 'outbound' AND lower(recipient) = ? LIMIT 1",
                    (em,),
                ).fetchone()
                if hit_m:
                    return "公司防撞单保护：该买家邮箱已由本司其他通道联系过，为防撞单已自动跳过"
                if mail_dom and not is_public_mail_domain(mail_dom):
                    hit_corp = conn.execute(
                        "SELECT 1 FROM leads WHERE lower(email) LIKE ? AND status != 'filtered' LIMIT 1",
                        (f"%@{mail_dom}",),
                    ).fetchone()
                    if hit_corp:
                        return "公司防撞单保护：该买家所属企业已由本司其他通道跟进，为防撞单已自动跳过"
            if reg_dom:
                hit_d = conn.execute(
                    "SELECT 1 FROM leads WHERE (lower(domain) = ? OR lower(domain) = ? OR lower(domain) LIKE ?) AND status != 'filtered' LIMIT 1",
                    (clean_dom, reg_dom, f"%.{reg_dom}"),
                ).fetchone()
                if hit_d:
                    return "公司防撞单保护：该买家官网已由本司其他通道建档跟进，为防撞单已自动跳过"
        except Exception:
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return None


def is_corporate_email_duplicate(email_addr: str, product_id: int, exclude_lead_id: int = 0) -> Optional[str]:
    em = (email_addr or "").strip().lower()
    if "@" not in em:
        return None
    _, _, mail_dom = em.partition("@")
    with get_conn() as conn:
        exact = conn.execute(
            "SELECT company_name FROM leads WHERE product_id = ? AND id != ? AND lower(email) = ? AND status != 'filtered' LIMIT 1",
            (product_id, exclude_lead_id, em),
        ).fetchone()
        if exact:
            return f"邮箱 {em} 已存在于客户【{exact['company_name']}】"

        if mail_dom and not is_public_mail_domain(mail_dom):
            corp = conn.execute(
                """
                SELECT company_name, email FROM leads
                WHERE product_id = ? AND id != ? AND status != 'filtered'
                  AND lower(email) LIKE ?
                LIMIT 1
                """,
                (product_id, exclude_lead_id, f"%@{mail_dom}"),
            ).fetchone()
            if corp:
                return f"同集团企业邮箱后缀 @{mail_dom} 已收录于【{corp['company_name']} ({corp['email']})】，自动合并防重"
    peer_hit = check_company_peer_collision(email_addr=em)
    if peer_hit:
        return peer_hit
    return None


# 从没发过信的旧记录：当时没找到邮箱，或表格里的领英链接被误当成官网而淘汰
_NEVER_CONTACTED_SQL = (
    " AND NOT (status = 'filtered' AND COALESCE(last_sent_at, '') = '' AND (COALESCE(email, '') = ''"
    " OR (source = 'customs_excel' AND grade_reason LIKE '第三方平台%')))"
)


def is_domain_or_company_duplicate(
    domain: str, company_name: str = "", product_id: int = 0, skip_never_contacted: bool = False
) -> bool:
    clean_dom = (domain or "").strip().lower()
    reg_dom = extract_registrable_domain(clean_dom)
    clean_name = (company_name or "").strip().lower()
    norm_name = _normalize_company_key(clean_name)
    plain_title = "".join(ch for ch in unicodedata.normalize("NFKD", clean_name) if ch.isascii() and ch.isalnum())
    if plain_title in _GENERIC_PAGE_TITLES:
        clean_name = norm_name = ""

    extra = _NEVER_CONTACTED_SQL if skip_never_contacted else ""
    with get_conn() as conn:
        if clean_dom:
            row = conn.execute(
                f"SELECT id FROM leads WHERE (lower(domain) = ? OR lower(domain) = ? OR lower(domain) LIKE ?){extra} LIMIT 1",
                (clean_dom, reg_dom, f"%.{reg_dom}"),
            ).fetchone()
            if row:
                return True
        if clean_name and len(clean_name) >= 5:
            row = conn.execute(
                f"SELECT id FROM leads WHERE lower(company_name) = ?{extra} LIMIT 1", (clean_name,)
            ).fetchone()
            if row:
                return True
        if norm_name and len(norm_name) >= 6:
            cand_rows = conn.execute(
                f"SELECT company_name FROM leads WHERE company_name != ''{extra}"
            ).fetchall()
            for cr in cand_rows:
                if _normalize_company_key(cr["company_name"]) == norm_name:
                    return True
    if clean_dom and check_company_peer_collision(domain=clean_dom):
        return True
    return False


def check_already_contacted_before_send(
    lead_id: int, email_addr: str, domain: str = "", product_id: int = 0
) -> Optional[str]:
    """发信前最后一道防重铁闸：校验该邮箱/同企业域名/历史出站记录/同公司防撞组是否曾经发过信或已退订拉黑"""
    em = (email_addr or "").strip().lower()
    reg_dom = extract_registrable_domain(domain)
    _, _, mail_dom = em.partition("@")

    with get_conn() as conn:
        if em:
            sent_msg = conn.execute(
                "SELECT sender, created_at FROM messages WHERE direction = 'outbound' AND lower(recipient) = ? LIMIT 1",
                (em,),
            ).fetchone()
            if sent_msg:
                return f"发信流水已记录曾向 {em} 发信（{sent_msg['created_at']} via {sent_msg['sender']}）"

            other_same = conn.execute(
                """
                SELECT id, company_name, status FROM leads
                WHERE id != ? AND lower(email) = ?
                  AND status IN ('sent_1', 'sent_2', 'replied', 'blacklisted')
                LIMIT 1
                """,
                (lead_id, em),
            ).fetchone()
            if other_same:
                return f"邮箱 {em} 已有发信/拉黑历史（客户：{other_same['company_name']} [{other_same['status']}]）"

            if mail_dom and not is_public_mail_domain(mail_dom):
                corp_sent = conn.execute(
                    """
                    SELECT company_name, email, status FROM leads
                    WHERE id != ? AND lower(email) LIKE ?
                      AND status IN ('sent_1', 'sent_2', 'replied', 'blacklisted')
                    LIMIT 1
                    """,
                    (lead_id, f"%@{mail_dom}"),
                ).fetchone()
                if corp_sent:
                    return f"同企业邮箱后缀 @{mail_dom} 已联系/拉黑（{corp_sent['company_name']} <{corp_sent['email']}>）"

        if reg_dom:
            dom_sent = conn.execute(
                """
                SELECT company_name, domain, status FROM leads
                WHERE id != ?
                  AND (lower(domain) = ? OR lower(domain) LIKE ?)
                  AND status IN ('sent_1', 'sent_2', 'replied', 'blacklisted')
                LIMIT 1
                """,
                (lead_id, reg_dom, f"%.{reg_dom}"),
            ).fetchone()
            if dom_sent:
                return f"主域名 {reg_dom} 已联系/拉黑过（{dom_sent['company_name']} [{dom_sent['domain']}]）"

    peer_hit = check_company_peer_collision(domain=domain, email_addr=em)
    if peer_hit:
        return peer_hit
    return None
