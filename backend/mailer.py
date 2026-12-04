import asyncio
import email
import imaplib
import json
import mimetypes
import random
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .config import COUNTRY_PROFILES
from .crypto_store import decrypt_secret
from .database import add_log, get_conn, get_setting, now_str, row_to_dict, rows_to_list, today_str
from .scraper import extract_root_domain


def clean_app_password(pwd: str) -> str:
    """自动解密（若已加密）并去除用户粘贴 Google 16位应用专用密码时中间自带的空格"""
    plain = decrypt_secret(pwd) if (pwd or "").startswith("enc:v1:") else (pwd or "")
    return plain.replace(" ", "").strip()


def is_customer_daytime(country_cn: str) -> bool:
    """判断客户所在国家当前是否处于白天适宜收信时段 (当地时间 08:00 ~ 19:30)"""
    if get_setting("respect_timezone", "1") != "1":
        return True
    prof = COUNTRY_PROFILES.get((country_cn or "").strip())
    if not prof:
        return True
    utc_now = datetime.now(timezone.utc)
    local_dt = utc_now + timedelta(hours=prof["tz_offset"])
    hour_float = local_dt.hour + local_dt.minute / 60.0
    return 8.0 <= hour_float <= 19.5


def reset_daily_counters_if_needed() -> None:
    today = today_str()
    with get_conn() as conn:
        conn.execute(
            "UPDATE mail_accounts SET sent_today = 0, sent_date = ? WHERE sent_date != ?",
            (today, today),
        )


def render_account_placeholders(text: str, account: Dict[str, Any]) -> str:
    """发信前将邮件正文中的 {SENDER_NAME} 与 {SENDER_TITLE} 替换为实际发件邮箱绑定的专属业务员姓名与职位"""
    person = (account.get("sender_person_name") or account.get("display_name") or "Jay").split("|")[0].strip()
    title = (account.get("sender_title") or "Export Manager").strip()
    out = (text or "").replace("{SENDER_NAME}", person).replace("{SENDER_TITLE}", title)
    return out


def pick_available_account(locked_account_id: int = 0, product_id: int = 0) -> Optional[Dict[str, Any]]:
    """
    智能挑选当前可发信的邮箱账号：
    1. 支持按产品线物理隔离（仅挑选通用邮箱 product_id=0 或绑定了当前 product_id 的专属邮箱）；
    2. 跟进邮件严格锁定原发件邮箱；
    3. 新客户错峰接力（全局任意两封自动发信至少间隔 4 分钟防关联）。
    """
    reset_daily_counters_if_needed()
    now = datetime.now()

    with get_conn() as conn:
        latest_row = conn.execute(
            "SELECT last_sent_at FROM mail_accounts WHERE last_sent_at != '' ORDER BY last_sent_at DESC LIMIT 1"
        ).fetchone()
        if latest_row and latest_row["last_sent_at"]:
            try:
                last_global = datetime.strptime(latest_row["last_sent_at"], "%Y-%m-%d %H:%M:%S")
                if (now - last_global).total_seconds() < 240:
                    return None
            except Exception:
                pass

        if locked_account_id > 0:
            acc = row_to_dict(
                conn.execute(
                    "SELECT * FROM mail_accounts WHERE id = ? AND enabled = 1", (locked_account_id,)
                ).fetchone()
            )
            if not acc or acc["sent_today"] >= acc["daily_limit"]:
                return None
            if _is_account_cooled_down(acc, now):
                return acc
            return None

        if product_id > 0:
            accounts = rows_to_list(
                conn.execute(
                    "SELECT * FROM mail_accounts WHERE enabled = 1 AND product_id IN (0, ?) ORDER BY CASE WHEN product_id = ? THEN 0 ELSE 1 END, sent_today ASC, last_sent_at ASC",
                    (product_id, product_id),
                ).fetchall()
            )
        else:
            accounts = rows_to_list(
                conn.execute(
                    "SELECT * FROM mail_accounts WHERE enabled = 1 ORDER BY sent_today ASC, last_sent_at ASC"
                ).fetchall()
            )
        for acc in accounts:
            if acc["sent_today"] >= acc["daily_limit"]:
                continue
            if _is_account_cooled_down(acc, now):
                return acc
    return None


def _is_account_cooled_down(acc: Dict[str, Any], now: datetime) -> bool:
    last_str = acc.get("last_sent_at") or ""
    if not last_str:
        return True
    try:
        last_dt = datetime.strptime(last_str, "%Y-%m-%d %H:%M:%S")
    except Exception:
        return True
    min_m = max(3, int(acc.get("min_interval_min") or 12))
    max_m = max(min_m, int(acc.get("max_interval_min") or 25))
    # 用账号 id + 今日已发数生成稳定的伪随机目标间隔，避免每次轮询波动
    rng = random.Random(f"{acc['id']}-{acc.get('sent_date')}-{acc.get('sent_today')}")
    target_seconds = rng.randint(min_m * 60, max_m * 60)
    return (now - last_dt).total_seconds() >= target_seconds


def _send_smtp_sync(
    account: Dict[str, Any],
    to_email: str,
    subject: str,
    body_text: str,
    in_reply_to: str = "",
    attachment_paths: Optional[List[Path]] = None,
) -> str:
    sender_email = account["email"].strip()
    sender_name = (account.get("display_name") or "").strip()
    pwd = clean_app_password(account["app_password"])
    host = account.get("smtp_host") or "smtp.gmail.com"
    port = int(account.get("smtp_port") or 465)

    domain_part = sender_email.split("@")[-1] if "@" in sender_email else "gmail.com"
    msg_id = make_msgid(domain=domain_part)

    msg = EmailMessage()
    msg["From"] = f"{sender_name} <{sender_email}>" if sender_name else sender_email
    msg["To"] = to_email.strip()
    msg["Subject"] = subject.strip()
    msg["Message-ID"] = msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    msg.set_content(body_text)

    for p in attachment_paths or []:
        if p and p.exists():
            ctype, encoding = mimetypes.guess_type(str(p))
            if ctype is None or encoding is not None:
                ctype = "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            msg.add_attachment(
                p.read_bytes(),
                maintype=maintype,
                subtype=subtype,
                filename=p.name,
            )

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=25, context=ctx) as server:
            server.login(sender_email, pwd)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=25) as server:
            server.ehlo()
            server.starttls(context=ctx)
            server.login(sender_email, pwd)
            server.send_message(msg)

    return msg_id


async def send_email_via_account(
    account: Dict[str, Any],
    to_email: str,
    subject: str,
    body_text: str,
    in_reply_to: str = "",
    attachment_paths: Optional[List[Path]] = None,
) -> str:
    rendered_body = render_account_placeholders(body_text, account)
    rendered_subj = render_account_placeholders(subject, account)
    msg_id = await asyncio.to_thread(
        _send_smtp_sync, account, to_email, rendered_subj, rendered_body, in_reply_to, attachment_paths
    )
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE mail_accounts
            SET sent_today = sent_today + 1, sent_date = ?, last_sent_at = ?, status_note = '收发正常'
            WHERE id = ?
            """,
            (today_str(), now_str(), account["id"]),
        )
    return msg_id


def _test_account_connection_sync(account: Dict[str, Any]) -> Tuple[bool, str]:
    email_addr = account["email"].strip()
    pwd = clean_app_password(account["app_password"])
    smtp_host = account.get("smtp_host") or "smtp.gmail.com"
    smtp_port = int(account.get("smtp_port") or 465)
    imap_host = account.get("imap_host") or "imap.gmail.com"
    imap_port = int(account.get("imap_port") or 993)

    ctx = ssl.create_default_context()
    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=15, context=ctx) as s:
                s.login(email_addr, pwd)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as s:
                s.starttls(context=ctx)
                s.login(email_addr, pwd)
    except Exception as exc:
        return False, f"SMTP 发信登录失败: {exc}"

    try:
        imap = imaplib.IMAP4_SSL(imap_host, imap_port)
        imap.login(email_addr, pwd)
        imap.select("INBOX", readonly=True)
        imap.logout()
    except Exception as exc:
        return False, f"IMAP 收信登录失败: {exc}"

    return True, "SMTP 发信与 IMAP 收信双向连接验证通过！"


async def verify_mail_account(account: Dict[str, Any]) -> Tuple[bool, str]:
    return await asyncio.to_thread(_test_account_connection_sync, account)


def _decode_mime_words(s: str) -> str:
    if not s:
        return ""
    out = []
    for part, enc in decode_header(s):
        if isinstance(part, bytes):
            try:
                out.append(part.decode(enc or "utf-8", errors="replace"))
            except Exception:
                out.append(part.decode("utf-8", errors="replace"))
        else:
            out.append(str(part))
    return "".join(out).strip()


def _extract_plain_body(msg: email.message.Message) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    body = payload.decode(charset, errors="replace")
                    break
        if not body:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    payload = part.get_payload(decode=True)
                    if payload:
                        charset = part.get_content_charset() or "utf-8"
                        html = payload.decode(charset, errors="replace")
                        body = re.sub(r"<[^>]+>", " ", html)
                        break
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            body = payload.decode(charset, errors="replace")

    # 剥离下方引用的长串历史原信，只聚焦客户新回复内容
    lines = []
    for ln in body.splitlines():
        if ln.strip().startswith(">"):
            continue
        if re.match(r"^On .+ wrote:$", ln.strip()) or re.match(r"^Am .+ schrieb .+:$", ln.strip()):
            break
        lines.append(ln)
    cleaned = "\n".join(lines).strip()
    return cleaned or body.strip()


def _fetch_recent_inbox_sync(account: Dict[str, Any]) -> List[Dict[str, str]]:
    email_addr = account["email"].strip().lower()
    pwd = clean_app_password(account["app_password"])
    imap_host = account.get("imap_host") or "imap.gmail.com"
    imap_port = int(account.get("imap_port") or 993)

    since_date = (datetime.now() - timedelta(days=4)).strftime("%d-%b-%Y")
    items: List[Dict[str, str]] = []

    imap = imaplib.IMAP4_SSL(imap_host, imap_port)
    try:
        imap.login(email_addr, pwd)
        imap.select("INBOX", readonly=True)
        typ, data = imap.search(None, f'(SINCE "{since_date}")')
        if typ != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[-35:]  # 每次检查最新 35 封收件即可，极速不卡顿
        for num in reversed(ids):
            typ, msg_data = imap.fetch(num, "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                continue
            raw_bytes = msg_data[0][1]
            if not isinstance(raw_bytes, bytes):
                continue
            msg = email.message_from_bytes(raw_bytes)
            _, from_addr = parseaddr(_decode_mime_words(msg.get("From", "")))
            from_addr = (from_addr or "").strip().lower()
            if not from_addr or from_addr == email_addr:
                continue
            msg_id_hdr = (msg.get("Message-ID") or "").strip()
            in_reply_to = (msg.get("In-Reply-To") or "").strip()
            subj = _decode_mime_words(msg.get("Subject", ""))
            body = _extract_plain_body(msg)
            items.append(
                {
                    "from_email": from_addr,
                    "from_domain": extract_root_domain(from_addr.split("@")[-1]) if "@" in from_addr else "",
                    "subject": subj,
                    "body": body[:4000],
                    "message_id": msg_id_hdr,
                    "in_reply_to": in_reply_to,
                }
            )
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return items


async def fetch_recent_inbox_messages(account: Dict[str, Any]) -> List[Dict[str, str]]:
    items = await asyncio.to_thread(_fetch_recent_inbox_sync, account)
    with get_conn() as conn:
        conn.execute(
            "UPDATE mail_accounts SET last_imap_check_at = ? WHERE id = ?",
            (now_str(), account["id"]),
        )
    return items


async def send_webhook_notification(
    title: str,
    company: str,
    country: str,
    intent_tag: str,
    customer_email: str,
    body_cn: str,
    via_account: str,
    webhook_url_override: str = "",
    webhook_type_override: str = "",
) -> Tuple[bool, str]:
    """自适应发送 飞书 / 企业微信 / 钉钉 群机器人通知卡片"""
    url = (webhook_url_override or get_setting("webhook_url", "")).strip()
    wtype = (webhook_type_override or get_setting("webhook_type", "feishu")).strip().lower()
    if not url:
        return False, "未配置机器人 Webhook 地址"

    # 自动根据 URL 域名纠正平台类型，防止用户选错标签
    if "qyapi.weixin.qq.com" in url:
        wtype = "wecom"
    elif "oapi.dingtalk.com" in url:
        wtype = "dingtalk"
    elif "feishu.cn" in url or "larksuite.com" in url:
        wtype = "feishu"

    summary_text = (
        f"【{title}】\n"
        f"客户公司：{company} ({country})\n"
        f"客户诉求：{intent_tag}\n"
        f"客户邮箱：{customer_email}\n"
        f"收件账号：{via_account}（已自动停止后续群发跟进）\n"
        f"中文译文：{body_cn[:350]}\n"
        f"👉 请打开 Mac《外贸AI拓客》【客户回信】页面附上产品目录人工回复！"
    )

    if wtype == "wecom":
        payload = {"msgtype": "text", "text": {"content": summary_text}}
    elif wtype == "dingtalk":
        # 钉钉机器人若设了安全关键词，带上常见词确保通过
        payload = {"msgtype": "text", "text": {"content": f"[外贸拓客通知] {summary_text}"}}
    else:
        payload = {"msg_type": "text", "content": {"text": summary_text}}

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code < 400:
                return True, "机器人通知发送成功！"
            return False, f"HTTP {resp.status_code}: {resp.text[:150]}"
    except Exception as exc:
        return False, f"推送异常: {exc}"
