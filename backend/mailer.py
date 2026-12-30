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
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .ai_engine import COUNTRY_ALIASES, get_country_profile
from .config import get_data_dir
from .crypto_store import decrypt_secret
from .database import add_log, get_active_product, get_conn, get_setting, now_str, row_to_dict, rows_to_list, today_str
from .net_helper import ensure_public_host, public_only_transport
from .scraper import extract_root_domain


# 邮箱状态备注的固定前缀：发信成功时不得覆盖它，前端据此标红
INBOX_FAIL_PREFIX = "收信失败"


def clean_app_password(pwd: str) -> str:
    """自动解密（若已加密）并去除用户粘贴 Google 16位应用专用密码时中间自带的空格"""
    plain = decrypt_secret(pwd) if (pwd or "").startswith("enc:v1:") else (pwd or "")
    return plain.replace(" ", "").strip()


# 国家 -> (IANA 时区名, 没有时区库时的固定偏移小时)。多时区大国取主要商业城市所在时区
_COUNTRY_TIMEZONES: Dict[str, Tuple[str, float]] = {
    "德国": ("Europe/Berlin", 1), "波兰": ("Europe/Warsaw", 1), "西班牙": ("Europe/Madrid", 1),
    "法国": ("Europe/Paris", 1), "意大利": ("Europe/Rome", 1), "荷兰": ("Europe/Amsterdam", 1),
    "比利时": ("Europe/Brussels", 1), "奥地利": ("Europe/Vienna", 1), "瑞士": ("Europe/Zurich", 1),
    "捷克": ("Europe/Prague", 1), "匈牙利": ("Europe/Budapest", 1), "瑞典": ("Europe/Stockholm", 1),
    "丹麦": ("Europe/Copenhagen", 1), "挪威": ("Europe/Oslo", 1), "英国": ("Europe/London", 0),
    "爱尔兰": ("Europe/Dublin", 0), "葡萄牙": ("Europe/Lisbon", 0), "希腊": ("Europe/Athens", 2),
    "罗马尼亚": ("Europe/Bucharest", 2), "保加利亚": ("Europe/Sofia", 2), "芬兰": ("Europe/Helsinki", 2),
    "乌克兰": ("Europe/Kiev", 2), "俄罗斯": ("Europe/Moscow", 3), "土耳其": ("Europe/Istanbul", 3),
    "美国": ("America/New_York", -5), "加拿大": ("America/Toronto", -5), "墨西哥": ("America/Mexico_City", -6),
    "巴西": ("America/Sao_Paulo", -3), "阿根廷": ("America/Argentina/Buenos_Aires", -3),
    "智利": ("America/Santiago", -4), "哥伦比亚": ("America/Bogota", -5), "秘鲁": ("America/Lima", -5),
    "厄瓜多尔": ("America/Guayaquil", -5), "乌拉圭": ("America/Montevideo", -3), "巴拿马": ("America/Panama", -5),
    "哥斯达黎加": ("America/Costa_Rica", -6), "危地马拉": ("America/Guatemala", -6),
    "沙特阿拉伯": ("Asia/Riyadh", 3), "阿联酋": ("Asia/Dubai", 4), "卡塔尔": ("Asia/Qatar", 3),
    "科威特": ("Asia/Kuwait", 3), "巴林": ("Asia/Bahrain", 3), "阿曼": ("Asia/Muscat", 4),
    "伊拉克": ("Asia/Baghdad", 3), "约旦": ("Asia/Amman", 3), "以色列": ("Asia/Jerusalem", 2),
    "埃及": ("Africa/Cairo", 2), "摩洛哥": ("Africa/Casablanca", 1), "阿尔及利亚": ("Africa/Algiers", 1),
    "南非": ("Africa/Johannesburg", 2), "尼日利亚": ("Africa/Lagos", 1), "肯尼亚": ("Africa/Nairobi", 3),
    "日本": ("Asia/Tokyo", 9), "韩国": ("Asia/Seoul", 9), "越南": ("Asia/Ho_Chi_Minh", 7),
    "泰国": ("Asia/Bangkok", 7), "印尼": ("Asia/Jakarta", 7), "马来西亚": ("Asia/Kuala_Lumpur", 8),
    "新加坡": ("Asia/Singapore", 8), "菲律宾": ("Asia/Manila", 8), "印度": ("Asia/Kolkata", 5.5),
    "巴基斯坦": ("Asia/Karachi", 5), "孟加拉国": ("Asia/Dhaka", 6), "哈萨克斯坦": ("Asia/Almaty", 5),
    "澳大利亚": ("Australia/Sydney", 10), "新西兰": ("Pacific/Auckland", 12),
}

# 周五、周六休息的国家（周日照常上班）；其余国家按周六、周日休息。阿联酋 2022 年起已改为周六、周日
_FRI_SAT_WEEKEND = {
    "沙特阿拉伯", "卡塔尔", "科威特", "巴林", "阿曼", "伊拉克", "约旦", "以色列", "埃及", "阿尔及利亚", "孟加拉国",
}


def _customer_local_time(country: str, utc_now: datetime) -> Optional[datetime]:
    """换算客户当地时间（自动处理夏令时）；不认识的国家返回 None"""
    tz_name, offset = _COUNTRY_TIMEZONES.get(country, ("", None))
    if tz_name:
        try:
            from zoneinfo import ZoneInfo

            return utc_now.astimezone(ZoneInfo(tz_name))
        except Exception:
            pass  # Windows 精简运行时可能没有时区库，退回固定偏移
    if offset is None:
        offset = get_country_profile(country).get("tz_offset")
    return None if offset is None else utc_now + timedelta(hours=offset)


def customer_send_window(country_cn: str) -> Optional[Dict[str, Any]]:
    """给首页「发信时段」用：客户当地与 UTC 相差几分钟、每周休息日（0=周日，与浏览器一致）；时区未知返回 None"""
    raw = (country_cn or "").strip()
    country = COUNTRY_ALIASES.get(raw, raw)
    utc_now = datetime.now(timezone.utc)
    local_dt = _customer_local_time(country, utc_now)
    if not country or local_dt is None:
        return None
    offset = local_dt.replace(tzinfo=None) - utc_now.replace(tzinfo=None)
    weekend = [5, 6] if country in _FRI_SAT_WEEKEND else [6, 0]
    return {"country": country, "offset_min": round(offset.total_seconds() / 60), "weekend": weekend}


def is_customer_daytime(country_cn: str, utc_now: Optional[datetime] = None) -> bool:
    """判断客户所在国家当前是否为工作日白天 (当地时间 09:00 ~ 19:30)"""
    if get_setting("respect_timezone", "1") != "1":
        return True
    raw = (country_cn or "").strip()
    country = COUNTRY_ALIASES.get(raw, raw)
    utc_now = utc_now or datetime.now(timezone.utc)
    local_dt = _customer_local_time(country, utc_now)
    if local_dt is None:
        return utc_now.weekday() < 5  # 国家未知，只避开周末
    weekend = (4, 5) if country in _FRI_SAT_WEEKEND else (5, 6)
    if local_dt.weekday() in weekend:
        return False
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


_account_error_cooldowns: Dict[Tuple[str, int], float] = {}
_account_refusal_streak: Dict[Tuple[str, int], int] = {}


def _account_cooldown_key(account_id: int) -> Tuple[str, int]:
    """按当前工作空间路径 + 邮箱ID隔离冷却状态，杜绝多租户间相同 account_id 互相误触发冷却"""
    return (str(get_data_dir()), int(account_id))


def mark_account_temporary_error(account_id: int, error_text: str = "") -> int:
    """当某邮箱发信发生临时限频/断连或认证报错时，将其短暂冷却避让，绝不阻塞其余正常邮箱接力"""
    low = (error_text or "").lower()
    key = _account_cooldown_key(account_id)
    cooldown_sec = 3600 if any(k in low for k in ("535", "auth", "credential", "password", "denied")) else 900
    if "535" in low or is_account_level_refusal(low):
        # 密码失效、限额、被风控不会很快自愈：连续出现时逐次延长，最长 12 小时，避免反复拿它试发拖累其他客户
        _account_refusal_streak[key] = streak = _account_refusal_streak.get(key, 0) + 1
        cooldown_sec = min(12 * 3600, cooldown_sec * 4 ** min(streak - 1, 4))
    _account_error_cooldowns[key] = time.monotonic() + cooldown_sec
    return cooldown_sec


def clear_account_cooldown(account_id: int) -> None:
    """发信成功、或用户改过邮箱设置后，立即恢复使用"""
    key = _account_cooldown_key(account_id)
    _account_error_cooldowns.pop(key, None)
    _account_refusal_streak.pop(key, None)


def _is_account_cooled_down(acc: Dict[str, Any], now: datetime) -> bool:
    acc_id = int(acc.get("id") or 0)
    if acc_id and time.monotonic() < _account_error_cooldowns.get(_account_cooldown_key(acc_id), 0.0):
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


class BadRecipientError(RuntimeError):
    """收件地址或邮件内容本身发不出去，与发信邮箱无关：换邮箱重试没有意义"""


class RecipientDeferredError(RuntimeError):
    """服务器暂时不收这位收件人的信：过一阵再试这位客户，不必停用发信邮箱"""


class ServerRejectedError(RuntimeError):
    """登录和收件人都正常，服务器看过正文后明确拒收：可能是账号被风控，也可能是这封信本身的问题"""


class SendUncertainError(RuntimeError):
    """邮件内容已开始传输但没等到服务器确认：对方可能已收到，绝不能自动重发"""

    def __init__(self, message: str, msg_id: str = ""):
        super().__init__(message)
        self.msg_id = msg_id


def is_account_level_refusal(text: str) -> bool:
    """服务器拒收是因为发信账号（限额、风控、无权限），而不是收件地址有问题"""
    low = re.sub(r"\S+@\S+", " ", text.lower())  # 去掉邮箱地址本身，免得 policy@ 之类的客户地址被当成原因
    return bool(re.search(r"\b[45]\.(4\.5|7\.\d+)\b|\brate\b", low)) or any(
        k in low
        for k in (
            "limit", "quota", "too many", "exceed", "spam", "blocked", "relay", "frequen", "auth",
            "denied", "not allowed", "suspend", "policy", "reputation", "blacklist", "sender",
        )
    )


def _is_bad_address_refusal(code: int, text: str) -> bool:
    low = text.lower()
    if not 500 <= code < 600:
        return False
    if re.search(r"\b5\.1\.[0-6]\b", low):
        return True
    if is_account_level_refusal(low):
        return False
    return code in (501, 510, 511, 550, 551, 553) or any(
        k in low for k in ("unknown", "no such", "not exist", "not found", "invalid", "unavailable", "syntax")
    )


def _refusal_detail(refused: Dict[str, Any]) -> str:
    out = []
    for addr, info in refused.items():
        code, txt = info if isinstance(info, tuple) and len(info) == 2 else ("", info)
        txt = txt.decode("utf-8", errors="replace") if isinstance(txt, bytes) else str(txt)
        out.append(f"{addr}: {code} {txt}".strip())
    return "; ".join(out)


def _classify_recipients_refused(refused: Dict[str, Any]) -> Optional[RuntimeError]:
    """全部收件人被拒时判断是谁的问题；返回 None 表示属于发信账号的问题"""
    detail = _refusal_detail(refused)
    codes = [int(v[0]) for v in refused.values() if isinstance(v, tuple) and str(v[0]).isdigit()]
    if codes and all(_is_bad_address_refusal(c, _refusal_detail({k: v})) for c, (k, v) in zip(codes, refused.items())):
        return BadRecipientError(f"收件地址无效，服务器拒收 ({detail})")
    if is_account_level_refusal(detail):
        return None
    return RecipientDeferredError(f"服务器暂时拒收该收件人 ({detail})")


def _smtp_execute(
    host: str,
    port: int,
    email_addr: str,
    pwd: str,
    timeout: int,
    fn,
):
    """连接并登录后执行 fn。只有连接/登录阶段失败才换方式重试；fn 一旦开始就只执行一次，避免同一封信重复投递"""
    ensure_public_host(host, port)
    attempts: List[Tuple[int, bool]] = [(port, False), (port, True)]
    if port == 465:
        attempts.append((587, True))

    last_exc: Optional[Exception] = None
    for idx, (try_port, ignore_eof) in enumerate(attempts):
        ctx = _make_ssl_context(ignore_eof=ignore_eof)
        started = finished = False
        result = None
        try:
            if try_port == 465:
                with smtplib.SMTP_SSL(host, try_port, timeout=timeout, context=ctx) as server:
                    server.login(email_addr, pwd)
                    started = True
                    result = fn(server)
                    finished = True
            else:
                with smtplib.SMTP(host, try_port, timeout=timeout) as server:
                    server.ehlo()
                    server.starttls(context=ctx)
                    server.login(email_addr, pwd)
                    started = True
                    result = fn(server)
                    finished = True
            return result
        except smtplib.SMTPAuthenticationError as exc:
            raise exc
        except Exception as exc:
            if finished:
                return result  # 邮件已被接收，只是断开连接时出错
            if started:
                raise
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
    refused_out: Optional[List[str]] = None,
    before_transmit: Optional[Any] = None,
) -> str:
    """refused_out：信已发出但个别收件人被拒时，把被拒地址写进这个列表。
    before_transmit(msg_id)：正文开始传输前的回调，供自动发信登记「可能已送达」。"""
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
    msg["Subject"] = " ".join(subject.split())  # 标题里混入换行会导致整封信无法生成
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

    transmitting = False

    def _do_send(server):
        raw_data = getattr(server, "data", None)

        def _data(payload):
            nonlocal transmitting
            if before_transmit is not None:
                before_transmit(msg_id)
            transmitting = True
            return raw_data(payload)

        if raw_data is not None:
            server.data = _data
        return server.send_message(msg, from_addr=sender_email, to_addrs=all_rcpts)

    try:
        refused = _smtp_execute(
            host,
            port,
            sender_email,
            pwd,
            smtp_timeout,
            _do_send,
        )
    except smtplib.SMTPRecipientsRefused as exc:
        raise (
            _classify_recipients_refused(exc.recipients)
            or RuntimeError(_format_mail_conn_error("SMTP 发信失败", RuntimeError(_refusal_detail(exc.recipients))))
        ) from exc
    except (smtplib.SMTPNotSupportedError, UnicodeError) as exc:
        raise BadRecipientError(f"收件地址含服务器不支持的字符: {to_email}") from exc
    except smtplib.SMTPDataError as exc:
        raise ServerRejectedError(_format_mail_conn_error("SMTP 服务器拒收正文", exc)) from exc
    except smtplib.SMTPResponseException as exc:
        raise RuntimeError(_format_mail_conn_error("SMTP 发信失败", exc)) from exc  # 服务器明确拒绝，肯定没有送达
    except Exception as exc:
        if transmitting:
            raise SendUncertainError(f"邮件已传给服务器但没等到确认，对方可能已收到: {exc}", msg_id) from exc
        raise RuntimeError(_format_mail_conn_error("SMTP 发信失败", exc)) from exc

    if refused and refused_out is not None:
        refused_out.extend(refused.keys())
    return msg_id


async def send_email_via_account(
    account: Dict[str, Any],
    to_email: str,
    subject: str,
    body_text: str,
    in_reply_to: str = "",
    attachment_paths: Optional[List[Path]] = None,
    cc_emails: Optional[List[str]] = None,
    refused_out: Optional[List[str]] = None,
    before_transmit: Optional[Any] = None,
) -> str:
    rendered_body = render_account_placeholders(body_text, account)
    rendered_subj = render_account_placeholders(subject, account)
    try:
        msg_id = await asyncio.to_thread(
            _send_smtp_sync, account, to_email, rendered_subj, rendered_body, in_reply_to, attachment_paths, cc_emails,
            refused_out, before_transmit,
        )
    except SendUncertainError:
        _count_account_sent(account["id"])  # 对方可能已收到，按已发送占用当日额度和发信间隔
        raise
    if refused_out:
        add_log("部分拒收", f"邮件已发出，但这些地址被服务器拒收：{', '.join(refused_out)}", "warn")
    _count_account_sent(account["id"])
    return msg_id


def _count_account_sent(account_id: int) -> None:
    clear_account_cooldown(account_id)
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE mail_accounts
            SET sent_today = sent_today + 1, sent_date = ?, last_sent_at = ?,
                status_note = CASE WHEN status_note LIKE ? THEN status_note ELSE '收发正常' END
            WHERE id = ?
            """,
            (today_str(), now_str(), f"{INBOX_FAIL_PREFIX}%", account_id),
        )


# ==================== 发信登记：保证同一位客户不会因重启、断线或同时点击而收到两封 ====================
# send_journal 每位客户最多一行。stage：claimed = 已占用、尚未传正文；data = 正文已开始传输，对方可能已收到
_BOOT_ID = uuid.uuid4().hex
_JOURNAL_STALE_SECONDS = 300  # 大于单次 SMTP 最长耗时，超过即视为中断


def claim_lead_send(lead_id: int, account_id: int, kind: str) -> bool:
    """发信前占用这位客户；已被另一处发信占用时返回 False。kind：first 首封 / followup 跟进"""
    with get_conn() as conn:
        return (
            conn.execute(
                "INSERT OR IGNORE INTO send_journal (lead_id, account_id, kind, stage, message_id, boot_id, created_at) VALUES (?, ?, ?, 'claimed', '', ?, ?)",
                (lead_id, account_id, kind, _BOOT_ID, now_str()),
            ).rowcount
            == 1
        )


def mark_lead_transmitting(lead_id: int, msg_id: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE send_journal SET stage = 'data', message_id = ? WHERE lead_id = ?", (msg_id, lead_id))


def release_lead_send(lead_id: int) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM send_journal WHERE lead_id = ?", (lead_id,))


def record_lead_sent(lead: Dict[str, Any], account: Dict[str, Any], kind: str, msg_id: str, subject: str, sent_at: str = "") -> None:
    """登记一封已发出的开发信或跟进信：客户状态、往来记录与发信登记在同一事务里更新"""
    sent_at = sent_at or now_str()
    prefix = "followup_" if kind == "followup" else ""
    body = render_account_placeholders(lead.get(f"{prefix}body_foreign") or "", account)
    body_cn = render_account_placeholders(lead.get(f"{prefix}body_cn") or "", account)
    followup_days = int(get_active_product().get("followup_days") or 5)
    with get_conn() as conn:
        if kind == "followup":
            conn.execute(
                "UPDATE leads SET status = 'sent_2', followup_count = followup_count + 1, followup_body_foreign = ?, followup_body_cn = ?, last_sent_at = ?, next_action_at = '', fail_count = 0, retry_after = '' WHERE id = ?",
                (body, body_cn, sent_at, lead["id"]),
            )
        else:
            next_follow = (datetime.now() + timedelta(days=followup_days)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                UPDATE leads SET
                    status = 'sent_1', assigned_account_id = ?, subject = ?, body_foreign = ?, body_cn = ?,
                    first_message_id = ?, last_sent_at = ?, next_action_at = ?, fail_count = 0, retry_after = ''
                WHERE id = ?
                """,
                (account["id"], subject, body, body_cn, msg_id, sent_at, next_follow, lead["id"]),
            )
        conn.execute(
            """
            INSERT INTO messages (lead_id, account_id, direction, sender, recipient, subject, body_original, body_cn, intent, message_id_header, created_at)
            VALUES (?, ?, 'outbound', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                lead["id"], account["id"], account["email"], lead["email"], subject, body, body_cn,
                "followup" if kind == "followup" else "", msg_id, sent_at,
            ),
        )
        conn.execute("DELETE FROM send_journal WHERE lead_id = ?", (lead["id"],))


def followup_subject(subject: str) -> str:
    return subject if (subject or "").lower().startswith("re:") else f"Re: {subject}"


def recover_interrupted_sends() -> int:
    """处理上次发信途中被重启、关机打断的记录：正文已开始传输的按已发送登记（宁可漏发也不重发），其余放回队列"""
    stale_before = (datetime.now() - timedelta(seconds=_JOURNAL_STALE_SECONDS)).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT * FROM send_journal WHERE boot_id != ? OR created_at < ?", (_BOOT_ID, stale_before)
            ).fetchall()
        )
    recovered = 0
    for row in rows:
        with get_conn() as conn:
            lead = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (row["lead_id"],)).fetchone())
            acc = row_to_dict(conn.execute("SELECT * FROM mail_accounts WHERE id = ?", (row["account_id"],)).fetchone())
        followup = row["kind"] == "followup"
        still_pending = lead and (
            lead["status"] == "sent_1" if followup else lead["status"] not in ("sent_1", "sent_2", "replied", "blacklisted")
        )
        if row["stage"] == "data" and still_pending and acc:
            subj = followup_subject(lead["subject"]) if followup else lead["subject"]
            record_lead_sent(lead, acc, row["kind"], row["message_id"], subj, sent_at=row["created_at"])
            add_log(
                "发信核对",
                f"上次向 {lead['company_name']} ({lead['email']}) 发信时程序中断，对方很可能已收到，已按「已发送」登记，避免重复发信",
                "warn",
            )
            recovered += 1
        else:
            release_lead_send(row["lead_id"])
    return recovered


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
        ensure_public_host(imap_host, imap_port)
        ctx = _make_ssl_context(ignore_eof=True)
        imap = imaplib.IMAP4_SSL(imap_host, imap_port, ssl_context=ctx)
        imap.login(email_addr, pwd)
        imap.select("INBOX", readonly=True)
        imap.logout()
    except Exception as exc:
        return False, _format_mail_conn_error("IMAP 收信登录失败", exc)

    return True, "连接正常，能发信也能收信"


async def verify_mail_account(account: Dict[str, Any]) -> Tuple[bool, str]:
    return await asyncio.to_thread(_test_account_connection_sync, account)


def _decode_mime_words(s: str) -> str:
    if not s:
        return ""
    out = []
    try:
        decoded = decode_header(s)
    except Exception:
        return str(s).strip()  # 邮件头编码损坏时保留原文，不影响后面的邮件
    for part, enc in decoded:
        if isinstance(part, bytes):
            try:
                out.append(part.decode(enc or "utf-8", errors="replace"))
            except Exception:
                out.append(part.decode("utf-8", errors="replace"))
        else:
            out.append(str(part))
    return "".join(out).strip()


def _decode_payload(part: email.message.Message, payload: bytes) -> str:
    """按邮件声明的字符集解码；字符集名称写错或不认识时退回 UTF-8，不抛异常"""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _extract_plain_body(msg: email.message.Message) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp:
                payload = part.get_payload(decode=True)
                if payload:
                    body = _decode_payload(part, payload)
                    break
        if not body:
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    payload = part.get_payload(decode=True)
                    if payload:
                        raw_html = _decode_payload(part, payload)
                        raw_html = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
                        raw_html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", raw_html)
                        body = _html.unescape(re.sub(r"<[^>]+>", " ", raw_html))
                        break
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            body = _decode_payload(msg, payload)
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


def is_sender_verification(from_addr: str, subject: str, body: str) -> bool:
    """
    对方邮箱的防垃圾系统扣下了我方来信，要求发件人先证明是真人（常见于巴西等地的 cPanel 邮箱，标题带 verify#编号）。
    不处理的话客户根本看不到我们的信，所以不能当成自动回执丢掉。
    """
    if re.search(r"verify#\S+", subject or "", re.I) or "spamarrest.com" in (from_addr or "").lower():
        return True
    head = re.sub(r"\s+", " ", (body or "")[:1500]).lower()
    return any(
        p in head
        for p in (
            "you are a real live human being",
            "é um ser humano real",
            "eres un ser humano real",
            "es un ser humano real y no",
            "verify that you are a human",
            "confirm that you are a human",
            "tira-teima",
        )
    )


def _classify_auto_ack(from_addr: str, msg: email.message.Message, subject: str, body: str) -> str:
    """
    判断来信是不是系统自动回执，返回三档：
    - "yes"  ：铁证（noreply 发件人、明确的自动回复邮件头、正文自称自动邮件），静默归档；
    - "maybe"：只是像。客服系统(Zendesk 等)与邮件群组转发的真人回信也带这些邮件头，
               「dziękujemy za kontakt(感谢联系)」更是真人常用客套话，必须交给 AI 看内容再定，不能直接丢；
    - "no"   ：正常来信。
    """
    f_low = (from_addr or "").lower()
    if any(k in f_low for k in ("noreply", "no-reply", "donotreply", "do-not-reply", "automailer", "auto-reply", "autoreply")):
        return "yes"
    auto_sub = str(msg.get("Auto-Submitted") or "").strip().lower()
    prec = str(msg.get("Precedence") or "").strip().lower()
    if auto_sub.startswith("auto-replied") or prec == "auto_reply":
        return "yes"
    if str(msg.get("X-Autoreply") or "").strip().lower() in ("yes", "1", "true"):
        return "yes"

    blob = f"{subject or ''}\n{(body or '')[:1200]}".lower()
    if any(
        p in blob
        for p in (
            "wiadomość wysyłana automatycznie",
            "wiadomosc wysylana automatycznie",
            "this is an automated message",
        )
    ):
        return "yes"

    if (
        (auto_sub and auto_sub != "no")
        or str(msg.get("X-Auto-Response-Suppress") or "").strip()
        or str(msg.get("List-Unsubscribe") or "").strip()
        or prec in ("junk", "bulk", "list")
    ):
        return "maybe"
    if any(
        p in blob
        for p in (
            "potwierdzenie dostarczenia",
            "automatically generated",
            "do not reply to this email",
            "please do not reply",
            "we have received your message",
            "ticket has been created",
            "dziękujemy za kontakt",
        )
    ):
        return "maybe"
    return "no"


def _extract_bounce_extra_text(msg: email.message.Message) -> str:
    """提取标准退信(DSN)里的 message/delivery-status、text/rfc822-headers 与内嵌原信头，防止漏抓被退收件人"""
    chunks: List[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            if ctype in ("message/delivery-status", "text/rfc822-headers"):
                payload = part.get_payload(decode=True)
                if payload:
                    chunks.append(_decode_payload(part, payload))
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


def _inbox_scan_window(account: Dict[str, Any], deep_scan: bool) -> Tuple[int, int]:
    """
    返回（回看天数, 最多封数）。平时看 5 天、深度补扫看 14 天；
    若该邮箱因密码失效、停机等原因断收更久，则一直补看到上次成功收信那天（最多 60 天），防止中间的回信永久漏掉。
    """
    since_days, max_fetch = (14, 160) if deep_scan else (5, 45)
    try:
        last_ok = datetime.strptime(account.get("last_imap_check_at") or "", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return since_days, max_fetch
    gap_days = (datetime.now() - last_ok).days + 2
    if gap_days > since_days:
        return min(60, gap_days), 300
    return since_days, max_fetch


def _parse_inbox_message(raw_bytes: bytes, own_email: str) -> Optional[Dict[str, Any]]:
    msg = email.message_from_bytes(raw_bytes)
    _, from_addr = parseaddr(_decode_mime_words(msg.get("From", "")))
    from_addr = (from_addr or "").strip().lower()
    if not from_addr or from_addr == own_email:
        return None
    raw_msg_id = (msg.get("Message-ID") or "").strip()
    date_hdr = (msg.get("Date") or "").strip()
    subj = _decode_mime_words(msg.get("Subject", ""))
    body = _extract_plain_body(msg)
    extra_dsn = _extract_bounce_extra_text(msg)
    # 若发件方服务器未附带 Message-ID，必须用不可变邮件指纹替代当前时间，彻底防止每 90 秒重复刷屏！
    if raw_msg_id:
        stable_msg_id = raw_msg_id
    else:
        fp_src = f"{own_email}|{from_addr}|{date_hdr}|{subj}|{body[:300]}".encode("utf-8", errors="ignore")
        stable_msg_id = "fp-" + hashlib.sha256(fp_src).hexdigest()[:24]
    is_bounce, bounced_emails, bounce_reason = detect_bounce_message(
        from_addr, msg, subj, body, extra_dsn=extra_dsn, own_email=own_email
    )
    is_verification = not is_bounce and is_sender_verification(from_addr, subj, body)
    ack = "no" if is_bounce or is_verification else _classify_auto_ack(from_addr, msg, subj, body)
    # 客户换邮箱回信时，只有这两个邮件头能证明它回的是我们哪一封信；直接上级 In-Reply-To 排最前
    parent_ids = re.findall(r"<[^<>\s]+>", str(msg.get("In-Reply-To") or ""))
    ref_ids = re.findall(r"<[^<>\s]+>", str(msg.get("References") or ""))
    return {
        "from_email": from_addr,
        "from_domain": extract_root_domain(from_addr.split("@")[-1]) if "@" in from_addr else "",
        "subject": subj,
        "body": body[:4000],
        "message_id": stable_msg_id,
        "thread_ids": list(dict.fromkeys(parent_ids + ref_ids[::-1]))[:20],
        "is_bounce": is_bounce,
        "bounced_emails": bounced_emails,
        "bounce_reason": bounce_reason,
        "is_verification": is_verification,
        "is_auto_ack": ack == "yes",
        "maybe_auto_ack": ack == "maybe",
    }


# 已处理完的邮件编号，按「工作空间 + 邮箱」隔离：(UIDVALIDITY, 建立时间, 编号集合)
# 只放内存：重启后整体重看一遍，靠 Message-ID 去重，不会漏也不会重复入库
_inbox_seen: Dict[Tuple[str, int, str], Tuple[str, float, set]] = {}
_INBOX_FULL_RECHECK_SECONDS = 6 * 3600  # 定期整体重看一遍，补上「先来信、后导入客户资料」这类情况


def _inbox_seen_uids(account: Dict[str, Any], uid_validity: str) -> set:
    key = (str(get_data_dir()), int(account.get("id") or 0), account["email"].strip().lower())
    cached = _inbox_seen.get(key)
    if not cached or cached[0] != uid_validity or time.monotonic() - cached[1] > _INBOX_FULL_RECHECK_SECONDS:
        cached = (uid_validity, time.monotonic(), set())
        _inbox_seen[key] = cached
    return cached[2]


def mark_inbox_item_done(account: Dict[str, Any], item: Dict[str, Any]) -> None:
    """来信处理完毕后登记，下一轮不再重复下载；处理失败的不登记，下一轮会再试"""
    if item.get("uid"):
        _inbox_seen_uids(account, item.get("uid_validity") or "").add(item["uid"])


def _fetch_recent_inbox_sync(account: Dict[str, Any], deep_scan: bool = False) -> List[Dict[str, Any]]:
    email_addr = account["email"].strip().lower()
    pwd = clean_app_password(account["app_password"])
    imap_host = account.get("imap_host") or "imap.gmail.com"
    imap_port = int(account.get("imap_port") or 993)

    ensure_public_host(imap_host, imap_port)
    since_days, max_fetch = _inbox_scan_window(account, deep_scan)
    since_date = (datetime.now() - timedelta(days=since_days)).strftime("%d-%b-%Y")
    items: List[Dict[str, Any]] = []

    imap = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=15, ssl_context=_make_ssl_context(ignore_eof=True))
    try:
        imap.login(email_addr, pwd)
        imap.select("INBOX", readonly=True)
        validity = imap.response("UIDVALIDITY")[1]
        uid_validity = validity[0].decode() if validity and isinstance(validity[0], bytes) else ""
        seen = _inbox_seen_uids(account, uid_validity)
        typ, data = imap.uid("SEARCH", None, f'(SINCE "{since_date}")')
        if typ != "OK":
            raise RuntimeError(f"邮箱服务器拒绝了收信查询: {data}")
        uids = [u.decode() for u in (data[0] or b"").split()][-max_fetch:] if data else []
        for uid in reversed(uids):
            if uid in seen:
                continue
            typ, msg_data = imap.uid("FETCH", uid, "(RFC822)")
            raw_bytes = next((part[1] for part in msg_data or [] if isinstance(part, tuple) and isinstance(part[1], bytes)), None)
            if typ != "OK" or raw_bytes is None:
                continue
            try:
                item = _parse_inbox_message(raw_bytes, email_addr)
            except Exception as exc:
                # 一封格式损坏的邮件不能连累同邮箱的其他回信
                add_log("收信异常", f"[{email_addr}] 有 1 封邮件格式异常无法解析，已跳过，请到邮箱网页版查看: {str(exc)[:80]}", "warn")
                seen.add(uid)
                continue
            if item:
                items.append({**item, "uid": uid, "uid_validity": uid_validity})
            else:
                seen.add(uid)  # 自己发给自己的邮件，无需处理
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return items


async def fetch_recent_inbox_messages(account: Dict[str, Any], deep_scan: bool = False) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_fetch_recent_inbox_sync, account, deep_scan)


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
    account_note: str = "（已自动停止后续群发跟进）",
    action_hint: str = "请打开《智拓AI》【客户回信】页面附上产品目录人工回复！",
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
        f"收件账号：{via_account}{account_note}\n"
        f"中文译文：{body_cn[:350]}\n"
        f"👉 {action_hint}"
    )

    if wtype == "wecom":
        payload = {"msgtype": "text", "text": {"content": summary_text}}
    elif wtype == "dingtalk":
        # 钉钉机器人若设了安全关键词，带上常见词确保通过
        payload = {"msgtype": "text", "text": {"content": f"[外贸拓客通知] {summary_text}"}}
    else:
        payload = {"msg_type": "text", "content": {"text": summary_text}}

    try:
        async with httpx.AsyncClient(timeout=10.0, transport=public_only_transport()) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code < 400:
                return True, "测试消息已发送"
            return False, f"HTTP {resp.status_code}: {resp.text[:150]}"
    except Exception as exc:
        return False, f"推送异常: {exc}"
