import asyncio
import email
import hashlib
import html as _html
import imaplib
import json
import mimetypes
import random
import re
import smtplib
import ssl
import time
import zlib
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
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
    """判断客户所在国家当前是否处于白天适宜收信时段 (当地时间 09:00 ~ 19:30)"""
    if get_setting("respect_timezone", "1") != "1":
        return True
    prof = COUNTRY_PROFILES.get((country_cn or "").strip())
    if not prof:
        return True
    utc_now = datetime.now(timezone.utc)
    local_dt = utc_now + timedelta(hours=prof["tz_offset"])
    hour_float = local_dt.hour + local_dt.minute / 60.0
    return 9.0 <= hour_float <= 19.5


def reset_daily_counters_if_needed() -> None:
    today = today_str()
    with get_conn() as conn:
        conn.execute(
            "UPDATE mail_accounts SET sent_today = 0, sent_date = ? WHERE sent_date != ?",
            (today, today),
        )


GENERIC_PREFIX_WORDS = {
    "sales", "sale", "export", "exports", "import", "imports", "info", "contact",
    "service", "services", "support", "admin", "office", "mail", "email", "team",
    "marketing", "market", "trade", "trading", "business", "b2b", "vip", "order",
    "orders", "inquiry", "enquiry", "quote", "quotation", "manager", "director",
    "ceo", "boss", "supply", "supplier", "factory", "oem", "odm", "hello", "hi",
    "cs", "hr", "finance", "account", "postmaster", "webmaster",
}

FALLBACK_ENGLISH_NAMES = [
    "Jay", "Elena", "Lucas", "Claire", "Daniel", "Hannah", "Leo", "Sophia",
    "Ryan", "Chloe", "Ethan", "Olivia", "Nathan", "Grace", "Victor", "Emma",
    " Aaron".strip(), "Mia", "Jason", "Rachel",
]

PUBLIC_WEBMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "msn.com", "yahoo.com", "icloud.com", "me.com", "qq.com", "vip.qq.com",
    "163.com", "126.com", "yeah.net", "sina.com", "sohu.com", "foxmail.com",
    "aliyun.com",
}


def derive_sender_person_from_email(email_addr: str) -> str:
    """
    根据发件邮箱前缀自动生成自然得体的英文业务员落款姓名：
    - elena@yingshunplastics.com -> 'Elena'
    - lucas.wang@yingshunplastics.com -> 'Lucas Wang'
    - jay01@yingshunplastics.com -> 'Jay'
    - sales02@ / export@ / 888@ 等职能词或编号号 -> 按邮箱哈希稳定分配固定自然英文名，避免出现生硬的 'Sales02'
    """
    em = (email_addr or "").strip().lower()
    local = em.split("@")[0] if "@" in em else em
    raw_tokens = [t for t in re.split(r"[._\-+]+", local) if t]

    clean_parts: List[str] = []
    for tok in raw_tokens:
        alpha = re.sub(r"\d+$", "", tok)
        alpha = re.sub(r"^\d+", "", alpha)
        if not alpha or not re.fullmatch(r"[a-z]+", alpha):
            continue
        if alpha in GENERIC_PREFIX_WORDS:
            continue
        if len(alpha) < 2 or len(alpha) > 15:
            continue
        clean_parts.append(alpha.capitalize())
        if len(clean_parts) >= 2:
            break

    if clean_parts:
        return " ".join(clean_parts)

    idx = zlib.crc32(em.encode("utf-8")) % len(FALLBACK_ENGLISH_NAMES)
    return FALLBACK_ENGLISH_NAMES[idx]


def extract_custom_sender_domain(email_addr: str) -> str:
    """若发件邮箱为企业自有域名/副域名，提取其根域名供落款网址自动同步；公共邮箱返回空字符串"""
    em = (email_addr or "").strip().lower()
    if "@" not in em:
        return ""
    dom = em.split("@", 1)[1].strip()
    if not dom or dom in PUBLIC_WEBMAIL_DOMAINS:
        return ""
    return dom


def render_account_placeholders(text: str, account: Dict[str, Any]) -> str:
    """
    发信前动态渲染落款占位符：
    1. 将 {SENDER_NAME} 替换为账号专属人名（若未填或为 auto 则按邮箱前缀自动生成）；
    2. 将 {SENDER_TITLE} 替换为职位头衔；
    3. 若发件账号属于企业域名（如 @yingshunplastics.com），自动将 {SENDER_DOMAIN} 及落款中的 Web: xxx.com 同步为当前发件邮箱域名，提升反垃圾邮件同域信任分！
    """
    sender_email = (account.get("email") or "").strip()
    raw_person = (account.get("sender_person_name") or "").strip()
    if not raw_person or raw_person.lower() == "auto":
        person = derive_sender_person_from_email(sender_email)
    else:
        person = raw_person.split("|")[0].strip()

    title = (account.get("sender_title") or "Export Manager").strip()
    out = (text or "").replace("{SENDER_NAME}", person).replace("{SENDER_TITLE}", title)

    custom_dom = extract_custom_sender_domain(sender_email)
    if custom_dom:
        out = out.replace("{SENDER_DOMAIN}", custom_dom)
        out = re.sub(
            r"(?i)(\bWeb\s*:\s*)(?:https?://)?(?:www\.)?[a-z0-9.\-]+\.[a-z]{2,12}",
            rf"\g<1>{custom_dom}",
            out,
        )
    else:
        out = out.replace("{SENDER_DOMAIN}", "www.yingsunplastics.com")
    return out


def pick_available_account(locked_account_id: int = 0, product_id: int = 0) -> Optional[Dict[str, Any]]:
    """
    智能挑选当前可发信的邮箱账号：
    1. 支持按产品线物理隔离（仅挑选通用邮箱 product_id=0 或绑定了当前 product_id 的专属邮箱）；
    2. 跟进邮件严格锁定原发件邮箱；
    3. 跨账号自适应错峰（按邮箱池总日上限动态调节跨号最小间隙 45~150 秒，既保安全又不卡 200~300 封/天放量）。
    """
    reset_daily_counters_if_needed()
    now = datetime.now()

    with get_conn() as conn:
        cap_row = conn.execute(
            "SELECT COUNT(*) AS enabled_cnt, COALESCE(SUM(daily_limit), 0) AS total_cap, COALESCE(SUM(sent_today), 0) AS total_sent FROM mail_accounts WHERE enabled = 1"
        ).fetchone()
        enabled_cnt = int(cap_row["enabled_cnt"] or 0) if cap_row else 0
        total_cap = int(cap_row["total_cap"] or 0) if cap_row else 0
        total_sent_today = int(cap_row["total_sent"] or 0) if cap_row else 0

        latest_row = conn.execute(
            "SELECT last_sent_at FROM mail_accounts WHERE enabled = 1 AND last_sent_at != '' ORDER BY last_sent_at DESC LIMIT 1"
        ).fetchone()
        if latest_row and latest_row["last_sent_at"]:
            try:
                last_global = datetime.strptime(latest_row["last_sent_at"], "%Y-%m-%d %H:%M:%S")
                # 多邮箱自适应真人随机错峰：
                # >=15 个号或 >180 封/天：全域每封随机隔 2~4 分钟 (120~240s)，单号自身仍严守 15~30 分钟冷却，白天轻松吃满 200+ 封；
                # 10~14 个号或 101~180 封/天：随机隔 2.5~4.6 分钟 (150~280s)；
                # <=9 个号且 <=100 封/天：随机隔 4~8 分钟 (240~480s)
                if enabled_cnt >= 15 or total_cap > 180:
                    gap_min, gap_max = 120, 240
                elif enabled_cnt >= 10 or total_cap > 100:
                    gap_min, gap_max = 150, 280
                else:
                    gap_min, gap_max = 240, 480
                g_rng = random.Random(f"global-gap-{today_str()}-{total_sent_today}-{latest_row['last_sent_at']}")
                global_gap_sec = g_rng.randint(gap_min, gap_max)
                if (now - last_global).total_seconds() < global_gap_sec:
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


_account_error_cooldowns: Dict[int, float] = {}


def mark_account_temporary_error(account_id: int, error_text: str = "") -> int:
    """当某邮箱发信发生临时限频/断连或认证报错时，将其短暂冷却避让，绝不阻塞其余正常邮箱接力"""
    low = (error_text or "").lower()
    cooldown_sec = 3600 if any(k in low for k in ("535", "auth", "credential", "password", "denied")) else 900
    _account_error_cooldowns[int(account_id)] = time.monotonic() + cooldown_sec
    return cooldown_sec


def _is_account_cooled_down(acc: Dict[str, Any], now: datetime) -> bool:
    acc_id = int(acc.get("id") or 0)
    if acc_id and time.monotonic() < _account_error_cooldowns.get(acc_id, 0.0):
        return False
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


def _make_ssl_context(ignore_eof: bool = False) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if ignore_eof and hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
        ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
    return ctx


def _format_mail_conn_error(prefix: str, exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if isinstance(exc, smtplib.SMTPAuthenticationError) or "535" in low or "authentication" in low:
        return f"{prefix}: 账号或客户端专用密码错误(535)"
    if any(tok in low for tok in ("unexpected_eof", "eof occurred", "ssl", "10054", "connection reset", "timed out")):
        return f"{prefix}: SSL握手被网络中断(多因梯子开全局/TUN拦截国内邮箱或杀软拦截465端口，请将代理设为规则/绕过大陆再试) [{msg}]"
    return f"{prefix}: {msg}"


def _smtp_execute(
    host: str,
    port: int,
    email_addr: str,
    pwd: str,
    timeout: int,
    fn,
):
    attempts: List[Tuple[int, bool]] = [(port, False), (port, True)]
    if port == 465:
        attempts.append((587, True))

    last_exc: Optional[Exception] = None
    for idx, (try_port, ignore_eof) in enumerate(attempts):
        ctx = _make_ssl_context(ignore_eof=ignore_eof)
        try:
            if try_port == 465:
                with smtplib.SMTP_SSL(host, try_port, timeout=timeout, context=ctx) as server:
                    server.login(email_addr, pwd)
                    return fn(server)
            else:
                with smtplib.SMTP(host, try_port, timeout=timeout) as server:
                    server.ehlo()
                    server.starttls(context=ctx)
                    server.login(email_addr, pwd)
                    return fn(server)
        except smtplib.SMTPAuthenticationError as exc:
            raise exc
        except Exception as exc:
            last_exc = exc
            low = str(exc).lower()
            if "535" in low or "authentication" in low:
                raise exc
            if idx + 1 < len(attempts):
                continue
    assert last_exc is not None
    raise last_exc


def parse_email_address_list(raw: str) -> List[str]:
    """解析逗号/分号/顿号/空格/换行分隔的多个邮箱地址，去重并返回规范化列表"""
    if not raw:
        return []
    tokens = re.split(r"[,，;；、\s]+", str(raw).strip())
    out: List[str] = []
    seen = set()
    for tok in tokens:
        t = tok.strip().strip("<>\"'()")
        if not t:
            continue
        low = t.lower()
        if "@" in t and "." in t.split("@", 1)[1] and low not in seen:
            seen.add(low)
            out.append(t)
    return out


def _is_valid_rfc_message_id(mid: str) -> bool:
    """校验是否为合法的 RFC 5322 Message-ID（含尖括号与@且无空白），严禁将内部 fp-/local- 去重指纹塞进 In-Reply-To 导致海外反垃圾拒收"""
    s = (mid or "").strip()
    if not s or any(ch.isspace() for ch in s):
        return False
    if s.startswith(("fp-", "local-", "bounce-")):
        return False
    return s.startswith("<") and s.endswith(">") and "@" in s[1:-1]


def _send_smtp_sync(
    account: Dict[str, Any],
    to_email: str,
    subject: str,
    body_text: str,
    in_reply_to: str = "",
    attachment_paths: Optional[List[Any]] = None,
    cc_emails: Optional[List[str]] = None,
) -> str:
    sender_email = account["email"].strip()
    sender_name = (account.get("display_name") or "").strip()
    pwd = clean_app_password(account["app_password"])
    host = account.get("smtp_host") or "smtp.gmail.com"
    port = int(account.get("smtp_port") or 465)

    domain_part = sender_email.split("@")[-1] if "@" in sender_email else "gmail.com"
    msg_id = make_msgid(domain=domain_part)

    to_list = parse_email_address_list(to_email)
    if not to_list:
        to_list = [to_email.strip()]
    to_lower_set = {x.lower() for x in to_list}
    cc_list: List[str] = []
    for raw_cc in (cc_emails or []):
        for addr in parse_email_address_list(raw_cc):
            if addr.lower() not in to_lower_set and addr.lower() not in {c.lower() for c in cc_list}:
                cc_list.append(addr)

    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, sender_email)) if sender_name else sender_email
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    msg["Subject"] = subject.strip()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = msg_id
    if _is_valid_rfc_message_id(in_reply_to):
        clean_reply_id = in_reply_to.strip()
        msg["In-Reply-To"] = clean_reply_id
        msg["References"] = clean_reply_id

    msg.set_content(body_text)

    has_attachments = False
    for item in attachment_paths or []:
        if isinstance(item, tuple) and len(item) == 2:
            p, disp_name = item[0], (item[1] or "").strip()
        else:
            p, disp_name = item, ""
        if p and Path(p).exists():
            p_obj = Path(p)
            fname = disp_name or p_obj.name
            ctype, encoding = mimetypes.guess_type(fname)
            if ctype is None or encoding is not None:
                ctype = "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            msg.add_attachment(
                p_obj.read_bytes(),
                maintype=maintype,
                subtype=subtype,
                filename=fname,
            )
            has_attachments = True

    all_rcpts = to_list + cc_list
    smtp_timeout = 90 if has_attachments else 30

    def _do_send(server):
        refused = server.send_message(msg, from_addr=sender_email, to_addrs=all_rcpts)
        if refused:
            detail = "; ".join(f"{k}: {v}" for k, v in refused.items())
            raise RuntimeError(f"SMTP 服务器拒收部分收件人 ({detail})")
        return refused

    try:
        _smtp_execute(
            host,
            port,
            sender_email,
            pwd,
            smtp_timeout,
            _do_send,
        )
    except Exception as exc:
        raise RuntimeError(_format_mail_conn_error("SMTP 发信失败", exc)) from exc

    return msg_id


async def send_email_via_account(
    account: Dict[str, Any],
    to_email: str,
    subject: str,
    body_text: str,
    in_reply_to: str = "",
    attachment_paths: Optional[List[Path]] = None,
    cc_emails: Optional[List[str]] = None,
) -> str:
    rendered_body = render_account_placeholders(body_text, account)
    rendered_subj = render_account_placeholders(subject, account)
    msg_id = await asyncio.to_thread(
        _send_smtp_sync, account, to_email, rendered_subj, rendered_body, in_reply_to, attachment_paths, cc_emails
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

    try:
        _smtp_execute(smtp_host, smtp_port, email_addr, pwd, 15, lambda s: s.noop())
    except Exception as exc:
        return False, _format_mail_conn_error("SMTP 发信登录失败", exc)

    try:
        ctx = _make_ssl_context(ignore_eof=True)
        imap = imaplib.IMAP4_SSL(imap_host, imap_port, ssl_context=ctx)
        imap.login(email_addr, pwd)
        imap.select("INBOX", readonly=True)
        imap.logout()
    except Exception as exc:
        return False, _format_mail_conn_error("IMAP 收信登录失败", exc)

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
                        raw_html = payload.decode(charset, errors="replace")
                        raw_html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
                        raw_html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", raw_html)
                        body = _html.unescape(re.sub(r"<[^>]+>", " ", raw_html))
                        break
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            body = payload.decode(charset, errors="replace")
            if msg.get_content_type() == "text/html":
                body = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", body)
                body = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", body)
                body = _html.unescape(re.sub(r"<[^>]+>", " ", body))

    # 还原残留 HTML 实体（如 &nbsp; / &oacute;）并折叠过量空行，防止把界面撑成空白页
    body = _html.unescape(body).replace("\xa0", " ")
    # 剥离下方引用的长串历史原信，只聚焦客户新回复内容
    lines = []
    for ln in body.splitlines():
        s_ln = ln.strip()
        if s_ln.startswith(">"):
            continue
        if re.match(r"^On .+ wrote:$", s_ln) or re.match(r"^Am .+ schrieb .+:$", s_ln):
            break
        lines.append(s_ln)
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return cleaned or re.sub(r"\n{3,}", "\n\n", body).strip()


def _detect_auto_ack_message(from_addr: str, msg: email.message.Message, subject: str, body: str) -> bool:
    """识别客服工单自动收件确认回执 / noreply 系统自动邮件，防止误报成人工待回客户"""
    f_low = (from_addr or "").lower()
    if any(k in f_low for k in ("noreply", "no-reply", "donotreply", "do-not-reply", "automailer", "auto-reply", "autoreply")):
        return True
    auto_sub = str(msg.get("Auto-Submitted") or "").strip().lower()
    if auto_sub and auto_sub != "no":
        return True
    if str(msg.get("X-Autoreply") or "").strip().lower() in ("yes", "1", "true"):
        return True
    if str(msg.get("X-Auto-Response-Suppress") or "").strip():
        return True
    prec = str(msg.get("Precedence") or "").strip().lower()
    if prec in ("auto_reply", "junk", "bulk", "list"):
        return True

    blob = f"{subject or ''}\n{(body or '')[:1200]}".lower()
    auto_phrases = (
        "wiadomość wysyłana automatycznie",
        "wiadomosc wysylana automatycznie",
        "potwierdzenie dostarczenia",
        "automatically generated",
        "this is an automated message",
        "do not reply to this email",
        "please do not reply",
        "we have received your message",
        "ticket has been created",
        "dziękujemy za kontakt",
    )
    if any(p in blob for p in auto_phrases):
        return True
    return False


def _extract_bounce_extra_text(msg: email.message.Message) -> str:
    """提取标准退信(DSN)里的 message/delivery-status、text/rfc822-headers 与内嵌原信头，防止漏抓被退收件人"""
    chunks: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            if ctype in ("message/delivery-status", "text/rfc822-headers"):
                payload = part.get_payload(decode=True)
                if payload:
                    chunks.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
                else:
                    raw_p = part.get_payload()
                    if isinstance(raw_p, list):
                        for sub in raw_p:
                            chunks.append(str(sub))
                    elif raw_p:
                        chunks.append(str(raw_p))
            elif ctype == "message/rfc822":
                raw_p = part.get_payload()
                if isinstance(raw_p, list):
                    for sub in raw_p[:1]:
                        if isinstance(sub, email.message.Message):
                            for hdr_k in ("To", "Cc", "Delivered-To", "Subject"):
                                hv = sub.get(hdr_k)
                                if hv:
                                    chunks.append(f"{hdr_k}: {_decode_mime_words(str(hv))}")
    return "\n".join(chunks)[:3000]


_BOUNCE_SENDER_TOKENS = (
    "mailer-daemon@",
    "mail-daemon@",
    "postmaster@",
    "mailsupport.aliyun.com",
    "system@qiye.aliyun.com",
    "bounce@",
    "bounces@",
    "bouncer@",
    "returned@",
    "maildelivery@",
)

_BOUNCE_SUBJECT_TOKENS = (
    "系统退信",
    "退信通知",
    "退信",
    "邮件被退回",
    "delivery status notification",
    "undelivered mail",
    "mail delivery failed",
    "failure notice",
    "returned mail",
    "delivery failure",
    "message not delivered",
    "undeliverable",
    "returned to sender",
    "nicht zustellbar",
    "nie dostarczono",
    "falha na entrega",
    "correo no entregado",
)


def detect_bounce_message(
    from_addr: str,
    msg: email.message.Message,
    subject: str,
    body: str,
    extra_dsn: str = "",
    own_email: str = "",
) -> Tuple[bool, List[str], str]:
    """
    全平台系统退信识别器（重点兼容阿里企业邮箱 no-reply@mailsupport.aliyun.com 中文/英文退信、
    Gmail/Microsoft 365/Exchange/IONOS 等标准 DSN 退信），返回 (是否退信, 被退收件人列表, 简短中文原因)。
    """
    f_low = (from_addr or "").strip().lower()
    s_low = (subject or "").strip().lower()
    ctype = (msg.get_content_type() or "").lower()
    report_type = str(msg.get_param("report-type") or "").lower()

    is_bounce = (
        any(tok in f_low for tok in _BOUNCE_SENDER_TOKENS)
        or any(tok in s_low for tok in _BOUNCE_SUBJECT_TOKENS)
        or (ctype == "multipart/report" and report_type == "delivery-status")
    )
    if not is_bounce:
        return False, [], ""

    combined = f"{extra_dsn or ''}\n{body or ''}"
    own_low = (own_email or "").strip().lower()

    def _is_system_addr(addr: str) -> bool:
        a = addr.strip().lower()
        if not a or a == own_low or a == f_low:
            return True
        if any(k in a for k in ("mailsupport.aliyun.com", "mailer-daemon@", "mail-daemon@", "postmaster@", "qiye.aliyun.com", "bounce@")):
            return True
        return False

    extracted: List[str] = []
    seen = set()

    def _add_addr(raw: str) -> None:
        a = (raw or "").strip().strip("<>\"'.,;()[]").lower()
        if not a or "@" not in a or _is_system_addr(a):
            return
        if a not in seen:
            seen.add(a)
            extracted.append(a)

    # 1) 优先匹配阿里邮箱中文退信『收信地址』字段与 RFC DSN 的 Final-Recipient / Original-Recipient / Failed-Recipient
    targeted_patterns = [
        r"收信地址\s*[:：\t ]+\s*([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15})",
        r"收件人地址\s*[:：\t ]+\s*([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15})",
        r"(?:Final|Original|Failed)-Recipient\s*:\s*(?:rfc822\s*;\s*)?<?([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15})>?",
        r"(?m)^To\s*:\s*.*?([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15})",
    ]
    for pat in targeted_patterns:
        for m in re.finditer(pat, combined, re.IGNORECASE):
            _add_addr(m.group(1))

    # 2) 兜底扫描正文和 DSN 中出现的全部外部收件人邮箱
    for m in re.finditer(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15}", combined):
        _add_addr(m.group(0))

    # 提取简短退信原因便于客户库展示
    reason_short = "收件方邮箱地址不存在或拒收"
    m_ali_reason = re.search(r"退信原因\s*[:：\t ]+([^\n\r]{4,80})", body or "")
    if m_ali_reason:
        reason_short = m_ali_reason.group(1).strip().rstrip("。.")
    else:
        low_blob = combined.lower()
        if "mailbox full" in low_blob or "quota" in low_blob or "over quota" in low_blob:
            reason_short = "对方邮箱空间已满无法收信"
        elif "550" in low_blob and ("unavailable" in low_blob or "not found" in low_blob or "no such user" in low_blob or "does not exist" in low_blob or "unknown" in low_blob):
            reason_short = "对方邮箱地址不存在或不可用 (550)"
        elif "spam" in low_blob or "blocked" in low_blob or "rejected" in low_blob or "policy" in low_blob:
            reason_short = "被对方邮件服务器安全策略拒收"

    return True, extracted, reason_short


def _fetch_recent_inbox_sync(account: Dict[str, Any], deep_scan: bool = False) -> List[Dict[str, Any]]:
    email_addr = account["email"].strip().lower()
    pwd = clean_app_password(account["app_password"])
    imap_host = account.get("imap_host") or "imap.gmail.com"
    imap_port = int(account.get("imap_port") or 993)

    since_days = 14 if deep_scan else 5
    max_fetch = 160 if deep_scan else 45
    since_date = (datetime.now() - timedelta(days=since_days)).strftime("%d-%b-%Y")
    items: List[Dict[str, Any]] = []

    imap = imaplib.IMAP4_SSL(imap_host, imap_port, ssl_context=_make_ssl_context(ignore_eof=True))
    try:
        imap.login(email_addr, pwd)
        imap.select("INBOX", readonly=True)
        typ, data = imap.search(None, f'(SINCE "{since_date}")')
        if typ != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[-max_fetch:]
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
            raw_msg_id = (msg.get("Message-ID") or "").strip()
            date_hdr = (msg.get("Date") or "").strip()
            in_reply_to = (msg.get("In-Reply-To") or "").strip()
            subj = _decode_mime_words(msg.get("Subject", ""))
            body = _extract_plain_body(msg)
            extra_dsn = _extract_bounce_extra_text(msg)
            # 若发件方服务器未附带 Message-ID，必须用不可变邮件指纹替代当前时间，彻底防止每 90 秒重复刷屏！
            if raw_msg_id:
                stable_msg_id = raw_msg_id
            else:
                fp_src = f"{email_addr}|{from_addr}|{date_hdr}|{subj}|{body[:300]}".encode("utf-8", errors="ignore")
                stable_msg_id = "fp-" + hashlib.sha256(fp_src).hexdigest()[:24]
            is_bounce, bounced_emails, bounce_reason = detect_bounce_message(
                from_addr, msg, subj, body, extra_dsn=extra_dsn, own_email=email_addr
            )
            is_auto_ack = False if is_bounce else _detect_auto_ack_message(from_addr, msg, subj, body)
            items.append(
                {
                    "from_email": from_addr,
                    "from_domain": extract_root_domain(from_addr.split("@")[-1]) if "@" in from_addr else "",
                    "subject": subj,
                    "body": body[:4000],
                    "message_id": stable_msg_id,
                    "in_reply_to": in_reply_to,
                    "is_bounce": is_bounce,
                    "bounced_emails": bounced_emails,
                    "bounce_reason": bounce_reason,
                    "is_auto_ack": is_auto_ack,
                }
            )
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return items


async def fetch_recent_inbox_messages(account: Dict[str, Any], deep_scan: bool = False) -> List[Dict[str, Any]]:
    items = await asyncio.to_thread(_fetch_recent_inbox_sync, account, deep_scan)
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
