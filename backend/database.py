import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, List, Optional

from .config import DB_PATH
from .crypto_store import decrypt_secret, encrypt_secret, is_masked_placeholder, mask_secret

_db_lock = threading.RLock()
SECRET_SETTING_KEYS = {"gemini_api_key", "serper_api_key"}


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


@contextmanager
def get_conn():
    with _db_lock:
        conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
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
                ai_draft_reply TEXT DEFAULT '',
                intent TEXT DEFAULT '',
                extracted_referral_email TEXT DEFAULT '',
                attachments_json TEXT DEFAULT '[]',
                message_id_header TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_messages_lead ON messages(lead_id);

            CREATE TABLE IF NOT EXISTS activity_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                level TEXT DEFAULT 'info',
                tag TEXT DEFAULT '系统',
                message TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

        # 全空白洁净设置（不携带 Mac 端的任何密钥）
        default_settings = {
            "gemini_api_key": "",
            "primary_model": "gemini-4-hydrogen",
            "fallback_model": "gemini-3.8-flash",
            "ai_interval_seconds": "13",
            "serper_api_key": "",
            "autopilot_enabled": "0",
            "auto_send_b_grade": "1",
            "prevent_sleep": "1",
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
        _ensure_column(conn, "leads", "manual_tier", "TEXT DEFAULT ''")
        _ensure_column(conn, "leads", "manual_note", "TEXT DEFAULT ''")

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

        # Windows 专版：仅预置【塑料家居 (Yingsun Plastics)】唯一主营专线！
        cnt = conn.execute("SELECT COUNT(*) AS c FROM products").fetchone()["c"]
        if cnt == 0:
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

        if mail_dom and mail_dom not in PUBLIC_FREE_MAIL_DOMAINS:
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
    return None


def is_domain_or_company_duplicate(domain: str, company_name: str = "", product_id: int = 0) -> bool:
    clean_dom = (domain or "").strip().lower()
    clean_name = (company_name or "").strip().lower()
    with get_conn() as conn:
        if clean_dom:
            row = conn.execute(
                "SELECT id FROM leads WHERE lower(domain) = ? LIMIT 1", (clean_dom,)
            ).fetchone()
            if row:
                return True
        if clean_name and len(clean_name) >= 5:
            row = conn.execute(
                "SELECT id FROM leads WHERE lower(company_name) = ? LIMIT 1", (clean_name,)
            ).fetchone()
            if row:
                return True
    return False
