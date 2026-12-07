import re
import smtplib
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import dns.resolver
import httpx
from bs4 import BeautifulSoup

# 平台站与无效黄页域名黑名单（0 Token 直接跳过）
PLATFORM_BLOCKLIST = {
    "alibaba.com", "1688.com", "aliexpress.com", "made-in-china.com", "globalsources.com",
    "amazon.com", "amazon.de", "amazon.co.uk", "amazon.es", "amazon.fr", "amazon.pl", "amazon.com.mx",
    "temu.com", "ebay.com", "ebay.de", "etsy.com", "walmart.com", "allegro.pl", "mercadolibre.com.mx",
    "facebook.com", "instagram.com", "linkedin.com", "youtube.com", "pinterest.com", "pinterest.de",
    "tiktok.com", "twitter.com", "x.com", "wikipedia.org", "yelp.com", "tripadvisor.com",
    "europages.com", "europages.de", "kompass.com", "wlw.de", "gelbeseiten.de", "panoramafirm.pl",
    "paginasamarillas.es", "seccionamarilla.com.mx", "thomasnet.com", "indiamart.com", "ec21.com",
    "dhgate.com", "shein.com", "faire.com", "google.com", "apple.com", "microsoft.com",
}

FAKE_EMAIL_DOMAINS = {
    "sentry.io", "sentry-next.wixpress.com", "wixpress.com", "example.com", "domain.com",
    "yourdomain.com", "email.com", "yoursite.com", "test.com", "cloudflare.com", "wordpress.org",
}

INVALID_EMAIL_PREFIXES = (
    "noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
    "privacy", "dataprivacy", "data-privacy", "data.privacy", "data_privacy", "dataprotection", "data-protection",
    "privacidade", "gdpr", "lgpd", "dpo", "rodo", "datenschutz", "encarregado", "compliance", "legal", "juridico",
    "unsubscribe", "optout", "abuse", "postmaster", "webmaster", "hostmaster", "security", "dmca",
    "jobs", "career", "careers", "vagas", "rh", "curriculo", "curriculos", "trabalhe", "talentos",
    "recrutamento", "selecao", "estagio", "karriere", "bewerbung", "rekrutacja", "praca", "emploi", "presse", "imprensa",
)

INVALID_EMAIL_EXACT_LOCALS = {
    "hr", "rh", "pr", "dpo", "lgpd", "gdpr", "rodo", "sac_lgpd", "jobs", "vagas", "presse", "press", "legal",
}

INVALID_EMAIL_CONTAINS = (
    "privacy", "privacidade", "dataprotect", "datenschutz", "gdpr", "lgpd",
    "noreply", "no-reply", "donotreply", "do-not-reply", "unsubscribe", "mailer-daemon",
    "recrutamento", "curriculo",
)


def is_invalid_email_address(email_addr: str) -> bool:
    em = (email_addr or "").strip().lower()
    if "@" not in em:
        return True
    local, _, dom = em.partition("@")
    if not local or not dom or dom in FAKE_EMAIL_DOMAINS:
        return True
    if local in INVALID_EMAIL_EXACT_LOCALS:
        return True
    if any(tok in local for tok in INVALID_EMAIL_CONTAINS):
        return True
    if any(local == p or local.startswith((p + ".", p + "-", p + "_", p)) for p in INVALID_EMAIL_PREFIXES):
        return True
    return False

# 采购 / 进口 / 供应商管理 / 决策层前缀词（多语种覆盖：英/葡/西/德/波/法/意 —— 仅此类一手精准邮箱可评 A 级！）
BUYER_KEYWORDS = (
    "purchas", "buyer", "buying", "sourcing", "procure", "import", "supply", "supplier", "vendor", "merchandising",
    "compras", "comprador", "importacao", "importacoes", "suprimentos", "fornecedor",  # 葡语/西语：采购/进口/供应链/供应商通道
    "einkauf", "beschaffung", "lieferant",                                             # 德语：采购/供应商对接
    "zakupy", "dostawc",                                                               # 波兰语：采购/供应商
    "achats", "approvisionnement", "fournisseur",                                      # 法语：采购
    "acquisti", "fornitori",                                                           # 意大利语：采购
    "ceo", "owner", "founder", "president", "director", "diretoria", "diretor", "gerencia", "gf", "geschaeftsfuehr", "zarzad", "socio",
)

# 销售 / 售后客服 / 其他部门前缀词（最高封顶 B 级，走 3 句话求引荐采购话术）
COLLEAGUE_KEYWORDS = (
    "sales", "sell", "commercial", "trade", "wholesale", "b2b", "account", "marketing", "event", "showroom", "loja",
    "sac", "atendimento", "ouvidoria", "suporte", "relacionamento", "cadastro", "financeiro", "nfe", "fiscal",
    "verkauf", "vertrieb",             # 德语：销售
    "ventas", "vendas", "comercial", "mayoreo", "atacado", "televendas",  # 西语/葡语：销售/批发部
    "sprzedaz", "handlowy", "hurt",    # 波兰语：销售/批发
    "ventes",                          # 法语：销售
    "vendite",                         # 意大利语：销售
)

# 前台总机公用邮箱（最高封顶 B 级）
GENERAL_KEYWORDS = (
    "info", "contact", "kontakt", "contacto", "contato", "contatti",
    "office", "biuro", "centrala", "sekretariat", "hello", "hola", "hallo", "ola",
    "mail", "email", "service", "support", "kundenservice", "enquiry", "inquiry", "admin", "recepcao",
)

# 优先穿透的官网内部链接关键词（新增葡语/西语/德语『成为供应商 seja-fornecedor / proveedores』及联系我们 fale-conosco）
CONTACT_LINK_PATTERNS = re.compile(
    r"(seja-fornecedor|seja-um-fornecedor|fornecedor|compras|proveedores|lieferanten|impressum|imprint|"
    r"fale-conosco|faleconosco|atendimento|contato|contact|kontakt|contacto|contatti|"
    r"quem-somos|institucional|about|ueber-uns|über-uns|o-nas|nosotros|quienes-somos|"
    r"wholesale|b2b|atacado|hurtownia|grosshandel|mayoreo)",
    re.IGNORECASE,
)

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,12}")
PHONE_REGEX = re.compile(r"(?:\+\d{1,3}[\s.\-]?)?(?:\(?\d{2,4}\)?[\s.\-]?)?\d{3,4}[\s.\-]?\d{3,5}")
WHATSAPP_LINK_REGEX = re.compile(r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=)(\+?\d{7,15})", re.IGNORECASE)

_mx_cache: Dict[str, bool] = {}


def extract_root_domain(url_or_domain: str) -> str:
    raw = (url_or_domain or "").strip().lower()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").lower()
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def is_blocked_platform(url_or_domain: str) -> bool:
    dom = extract_root_domain(url_or_domain)
    if not dom:
        return True
    for blocked in PLATFORM_BLOCKLIST:
        if dom == blocked or dom.endswith("." + blocked):
            return True
    if dom.endswith(".cn"):
        return True
    # 拦截全球带国家后缀的政府、教育、军方及市政机构站点 (如 .gov.br / .pr.gov.br / .gob.mx / .gouv.fr / .edu.pl / .ac.uk)
    if re.search(r"\.(?:gov|gob|gouv|edu|mil)(?:\.|$)", dom) or re.search(r"\.ac\.[a-z]{2}$", dom):
        return True
    return False


def check_chinese_competitor_signals(text: str, custom_excludes: str = "") -> Optional[str]:
    """检测网页是否明显为中国出口同行或包含排除词，返回命中原因，未命中返回 None"""
    low = (text or "").lower()
    cn_signals = [
        ("+86-", "检测到 +86 中国电话区号"),
        ("+86 ", "检测到 +86 中国电话区号"),
        ("yiwu ", "检测到义乌同行特征"),
        ("qingdao ", "检测到青岛同行特征"),
        ("ningbo ", "检测到宁波同行特征"),
        ("taizhou ", "检测到台州同行特征"),
        ("shenzhen ", "检测到深圳同行特征"),
        ("zhejiang", "检测到浙江工厂地址"),
        ("guangdong", "检测到广东工厂地址"),
        ("shandong", "检测到山东工厂地址"),
    ]
    for token, reason in cn_signals:
        if token in low:
            return reason

    if custom_excludes:
        for kw in [x.strip().lower() for x in custom_excludes.split(",") if x.strip()]:
            if kw in ("+86", "china", "alibaba", "amazon", "temu", "aliexpress", "ebay", "etsy"):
                continue
            if len(kw) >= 4 and kw in low:
                return f"命中排除词: {kw}"
    return None


_email_probe_cache: Dict[str, bool] = {}


def _smtp_rcpt_probe(mx_host: str, target_email: str) -> Optional[bool]:
    """
    尝试 3 秒超时的轻量 SMTP RCPT TO 探活：
    - 若目标服务器明确返回 550~559 硬拒绝（查无此人），返回 False 精准剔除；
    - 若返回 250/251 接受，返回 True；
    - 若本地宽带/代理封禁 25 端口导致连接超时或 4xx 临时响应，返回 None（交由 MX 结果兜底，绝不误杀）。
    """
    try:
        with smtplib.SMTP(host=mx_host, port=25, timeout=3.0) as smtp:
            smtp.ehlo_or_helo_if_needed()
            code_m, _ = smtp.mail("verify@check-mx-probe.org")
            if code_m >= 500:
                return None
            code_r, _ = smtp.rcpt(target_email)
            if 550 <= code_r <= 559:
                return False
            if 200 <= code_r < 300:
                return True
    except Exception:
        return None
    return None


def verify_email_mx(email: str) -> bool:
    """双层邮箱核验：DNS MX/A 域名存活校验 + 3秒 SMTP RCPT TO 硬退信(550查无此人)精准过滤"""
    em = (email or "").strip().lower()
    if "@" not in em:
        return False
    if em in _email_probe_cache:
        return _email_probe_cache[em]

    domain = em.split("@", 1)[1].strip().lower()
    if not domain or "." not in domain:
        return False

    resolver = dns.resolver.Resolver()
    resolver.lifetime = 4.0
    resolver.timeout = 2.5
    mx_hosts: List[str] = []

    try:
        answers = resolver.resolve(domain, "MX")
        sorted_mx = sorted(answers, key=lambda r: getattr(r, "preference", 10))
        mx_hosts = [str(r.exchange).rstrip(".") for r in sorted_mx if getattr(r, "exchange", None)]
    except Exception:
        mx_hosts = []

    if not mx_hosts:
        if domain in _mx_cache:
            valid = _mx_cache[domain]
        else:
            try:
                answers_a = resolver.resolve(domain, "A")
                valid = len(answers_a) > 0
            except Exception:
                valid = False
            _mx_cache[domain] = valid
        _email_probe_cache[em] = valid
        return valid

    _mx_cache[domain] = True
    # 尝试对首台 MX 服务器做快速 RCPT 查无此人探测（若 25 端口被宽带封锁则返回 None 不误杀）
    probe_res = _smtp_rcpt_probe(mx_hosts[0], em)
    final_ok = False if probe_res is False else True
    _email_probe_cache[em] = final_ok
    return final_ok


def classify_email_role(email: str, site_domain: str = "") -> Tuple[str, int]:
    """
    将邮箱分为三类并打优先级分（分越高越优先选为主联系邮箱）：
    - buyer: 采购/进口/老板直属 -> 走【主力开发信】
    - colleague: 销售/业务/具体同事名 -> 走【3句话礼貌求引荐信】
    - general: 前台公邮 (info@/office@) -> 走【礼貌转交+精简钩子信】
    """
    local, _, dom = email.lower().partition("@")
    bonus = 15 if (site_domain and (dom == site_domain or dom.endswith("." + site_domain))) else 0

    for kw in BUYER_KEYWORDS:
        if kw in local:
            return ("buyer", 90 + bonus)

    for kw in GENERAL_KEYWORDS:
        if local == kw or local.startswith(kw + ".") or local.startswith(kw + "-"):
            return ("general", 50 + bonus)

    for kw in COLLEAGUE_KEYWORDS:
        if kw in local:
            return ("colleague", 75 + bonus)

    # 形如 thomas.weber@ 或 anna@ 等具体员工个人邮箱，非常有价值（可能是老板本人或业务骨干）
    if re.match(r"^[a-z]{2,15}([._\-][a-z]{2,15})?$", local):
        return ("colleague", 78 + bonus)

    return ("general", 55 + bonus)


def clean_and_rank_emails(raw_emails: List[str], site_domain: str = "") -> List[Dict[str, Any]]:
    seen = set()
    candidates = []
    bad_ext = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".woff", ".pdf")

    for e in raw_emails:
        em = e.strip().strip(".,;:()[]<>\"'").lower()
        if not em or em in seen or len(em) > 80:
            continue
        if em.endswith(bad_ext):
            continue
        local, _, dom = em.partition("@")
        if is_invalid_email_address(em):
            continue
        seen.add(em)
        role, priority = classify_email_role(em, site_domain)
        candidates.append({"email": em, "role": role, "priority": priority})

    candidates.sort(key=lambda x: x["priority"], reverse=True)
    return candidates


def extract_emails_from_html(html: str) -> List[str]:
    # 先还原常见防爬混淆写法，如 info [at] domain.de / info(at)domain.de
    normalized = re.sub(r"\s*[\[\(]\s*at\s*[\]\)]\s*", "@", html, flags=re.IGNORECASE)
    found = list(EMAIL_REGEX.findall(normalized))
    for m in re.findall(r"mailto:([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,12})", html, flags=re.IGNORECASE):
        found.append(m)
    return found


def extract_whatsapp_or_phone(html: str, soup: BeautifulSoup) -> str:
    wa_match = WHATSAPP_LINK_REGEX.search(html)
    if wa_match:
        num = wa_match.group(1)
        return num if num.startswith("+") else f"+{num}"

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("tel:"):
            tel = re.sub(r"[^\d+]", "", href[4:])
            if len(tel) >= 8:
                return tel

    text_sample = soup.get_text(" ", strip=True)[:6000]
    for m in PHONE_REGEX.findall(text_sample):
        digits = re.sub(r"\D", "", m)
        if 9 <= len(digits) <= 15:
            return m.strip()
    return ""


def extract_impressum_person(text: str) -> str:
    """尝试从德国/欧洲 Impressum 页面提取法人代表姓名 (Geschäftsführer / Inhaber)"""
    patterns = [
        r"(?:Geschäftsführer|Geschäftsführung|Inhaber|Vertreten durch|Managing Director|Prezes Zarządu)\s*[:\-]?\s*([A-ZÄÖÜ][a-zäöüß]+\s+[A-ZÄÖÜ][a-zäöüß]+)",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(1).strip()
    return ""


async def scrape_company_website(url: str) -> Dict[str, Any]:
    """
    抓取目标客户官网首页，并自动穿透最多 3 个联系方式/关于我们/Impressum 子页面，
    汇总干净文本、提取并验真最佳邮箱、判断邮箱角色、提取电话/WhatsApp与负责人。
    """
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    site_domain = extract_root_domain(url)
    root_url = f"https://{site_domain}" if site_domain else url
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7,es;q=0.7,de;q=0.6,pl;q=0.6",
        "Upgrade-Insecure-Requests": "1",
    }

    all_raw_emails: List[str] = []
    collected_texts: List[str] = []
    phone_wa = ""
    contact_person = ""
    site_title = ""

    async with httpx.AsyncClient(timeout=13.0, follow_redirects=True, verify=False, headers=headers) as client:
        resp = None
        home_html = ""
        last_err = ""
        # 优先尝试根域名首页，若遇 403/404 则自动回退尝试原始搜索内页 URL
        try_urls = [root_url] if root_url.rstrip("/") == url.rstrip("/") else [root_url, url]
        for try_u in try_urls:
            try:
                r = await client.get(try_u)
                if r.status_code < 400 and r.text:
                    resp = r
                    home_html = r.text
                    break
                last_err = f"HTTP {r.status_code}"
            except Exception as exc:
                last_err = str(exc)

        if resp is None:
            return {"reachable": False, "error": last_err or "无法访问"}

        soup = BeautifulSoup(home_html, "html.parser")
        if soup.title and soup.title.string:
            site_title = soup.title.string.strip()[:120]

        all_raw_emails.extend(extract_emails_from_html(home_html))
        phone_wa = extract_whatsapp_or_phone(home_html, soup)

        # 挑选值得穿透的子链接（最高优先：供应商采购通道 seja-fornecedor / compras / proveedores / impressum / fale-conosco）
        sub_urls: List[str] = []
        seen_sub = {str(resp.url).rstrip("/"), root_url.rstrip("/")}
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            anchor_txt = (a.get_text(" ", strip=True) or "")[:50]
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            full_u = urljoin(str(resp.url), href)
            if extract_root_domain(full_u) != site_domain:
                continue
            norm_u = full_u.split("#")[0].rstrip("/")
            if norm_u in seen_sub:
                continue
            combo = href + " " + anchor_txt
            if CONTACT_LINK_PATTERNS.search(combo):
                seen_sub.add(norm_u)
                if re.search(r"fornecedor|compras|proveedor|einkauf|impressum", combo, re.I):
                    sub_urls.insert(0, full_u)
                elif re.search(r"fale-conosco|contato|contact|kontakt|contacto|atendimento", combo, re.I):
                    sub_urls.insert(min(1, len(sub_urls)), full_u)
                else:
                    sub_urls.append(full_u)

        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        home_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:2500]
        collected_texts.append(f"[首页标题: {site_title}] {home_text}")

        for sub_u in sub_urls[:4]:
            try:
                s_resp = await client.get(sub_u)
                if s_resp.status_code < 400 and s_resp.text:
                    s_html = s_resp.text
                    all_raw_emails.extend(extract_emails_from_html(s_html))
                    s_soup = BeautifulSoup(s_html, "html.parser")
                    if not phone_wa:
                        phone_wa = extract_whatsapp_or_phone(s_html, s_soup)
                    for tag in s_soup(["script", "style", "noscript", "svg"]):
                        tag.decompose()
                    s_txt = re.sub(r"\s+", " ", s_soup.get_text(" ", strip=True))
                    if not contact_person:
                        contact_person = extract_impressum_person(s_txt)
                    collected_texts.append(f"[子页 {sub_u}]: {s_txt[:1000]}")
            except Exception:
                continue

    ranked = clean_and_rank_emails(all_raw_emails, site_domain)
    valid_emails = []
    for item in ranked[:6]:
        if verify_email_mx(item["email"]):
            valid_emails.append(item)

    best_email = valid_emails[0]["email"] if valid_emails else ""
    best_role = valid_emails[0]["role"] if valid_emails else "general"

    combined_text = "\n".join(collected_texts)[:4200]
    return {
        "reachable": True,
        "title": site_title,
        "domain": site_domain,
        "summary_text": combined_text,
        "best_email": best_email,
        "best_role": best_role,
        "mx_valid": 1 if best_email else 0,
        "all_emails": [x["email"] for x in valid_emails],
        "phone_whatsapp": phone_wa,
        "contact_person": contact_person,
    }


def _sanitize_query_for_serper_free_tier(q: str) -> str:
    """
    兼容 Serper.dev 免费 2500 次账号的语法限制：
    当查询因引号、减号排除词(-alibaba)、OR 或 @ 触发 400 'Query pattern not allowed for free accounts' 时，
    自动清洗为纯净自然语言关键词重试（平台站由本地 is_blocked_platform 二次精准过滤）。
    """
    cleaned = re.sub(r"\s-\S+", " ", q or "")
    cleaned = re.sub(r"\b(?:OR|AND|SITE)\b", " ", cleaned)
    cleaned = re.sub(r'["\'()@:]', " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


async def serper_google_search(
    query: str, api_key: str, mode: str = "google_web", gl: str = "de", hl: str = "de", num: int = 10, start_page: int = 1
) -> List[Dict[str, Any]]:
    """调用 Serper.dev 接口执行 Google 全球网页搜索或 Google Maps 实体商家搜索（自动兼容免费账号限制并支持深翻页）"""
    if not api_key:
        raise ValueError("尚未配置 Serper 谷歌搜索 API Key")

    headers = {"X-API-KEY": api_key.strip(), "Content-Type": "application/json"}
    results: List[Dict[str, Any]] = []
    # Serper 免费账号强制要求单页 num <= 10，若传 15/20 会直接返回 400 Bad Request
    safe_num = 10

    async with httpx.AsyncClient(timeout=18.0) as client:
        if mode == "google_maps":
            clean_map_q = _sanitize_query_for_serper_free_tier(query) or query
            payload: Dict[str, Any] = {"q": clean_map_q, "gl": gl, "hl": hl}
            if start_page > 1:
                payload["page"] = start_page
            resp = await client.post("https://google.serper.dev/places", headers=headers, json=payload)
            if resp.status_code == 400:
                resp = await client.post("https://google.serper.dev/places", headers=headers, json={"q": clean_map_q, "gl": gl})
            resp.raise_for_status()
            data = resp.json()
            for item in data.get("places", []):
                website = item.get("website") or ""
                if not website or is_blocked_platform(website):
                    continue
                results.append(
                    {
                        "company_name": (item.get("title") or "").strip(),
                        "website": website,
                        "domain": extract_root_domain(website),
                        "snippet": f"地图商家类别: {item.get('category', '')} | 地址: {item.get('address', '')}",
                        "phone": item.get("phoneNumber") or "",
                        "source": "google_maps",
                    }
                )
        else:
            page_count = 2 if num > 10 else 1
            active_q = query.strip()

            for page_no in range(start_page, start_page + page_count):
                payload = {"q": active_q, "gl": gl, "hl": hl, "num": safe_num}
                if page_no > 1:
                    payload["page"] = page_no

                resp = await client.post("https://google.serper.dev/search", headers=headers, json=payload)
                if resp.status_code == 400:
                    # 免费账号拒绝了复杂语法（引号/排除符/翻页等），立即清洗为纯自然搜索词自动无感重试
                    fallback_q = _sanitize_query_for_serper_free_tier(active_q)
                    if not fallback_q:
                        break
                    active_q = fallback_q
                    retry_payload: Dict[str, Any] = {"q": active_q, "gl": gl, "num": safe_num}
                    if page_no > 1:
                        retry_payload["page"] = page_no
                    resp = await client.post("https://google.serper.dev/search", headers=headers, json=retry_payload)

                resp.raise_for_status()
                data = resp.json()
                for item in data.get("organic", []):
                    link = item.get("link") or ""
                    if not link or is_blocked_platform(link):
                        continue
                    dom = extract_root_domain(link)
                    if any(x["domain"] == dom for x in results):
                        continue
                    title = (item.get("title") or dom).split(" - ")[0].split(" | ")[0].strip()
                    results.append(
                        {
                            "company_name": title[:100] or dom,
                            "website": link,
                            "domain": dom,
                            "snippet": (item.get("snippet") or "").strip(),
                            "phone": "",
                            "source": "google_web",
                        }
                    )
    return results


async def deep_hunt_emails_via_google(
    domain: str, api_key: str, gl: str = "us"
) -> List[Dict[str, Any]]:
    """
    全网猎头补刀大招（兼容 Serper 免费账号规则，不使用被免费层拦截的 @ / OR / 引号算子）
    """
    if not domain or not api_key:
        return []
    headers = {"X-API-KEY": api_key.strip(), "Content-Type": "application/json"}
    queries_try = [
        f"{domain} email compras importacao purchasing einkauf contato",
        f"{domain} email contact info",
    ]
    raw_found: List[str] = []

    try:
        async with httpx.AsyncClient(timeout=14.0) as client:
            for q in queries_try:
                resp = await client.post(
                    "https://google.serper.dev/search",
                    headers=headers,
                    json={"q": q, "gl": gl, "num": 10},
                )
                if resp.status_code == 200:
                    for item in resp.json().get("organic", []):
                        blob = f"{item.get('title', '')} {item.get('snippet', '')}"
                        raw_found.extend(extract_emails_from_html(blob))
                if raw_found:
                    break
    except Exception:
        return []

    ranked = clean_and_rank_emails(raw_found, domain)
    verified = []
    for it in ranked[:6]:
        if verify_email_mx(it["email"]):
            verified.append(it)
    return verified


async def lookup_website_for_customs_company(
    company_name: str, country: str, api_key: str, gl: str = "us"
) -> Optional[Dict[str, str]]:
    """为老海关 Excel 表中仅有公司英文名的采购商联网查找现存官方网站"""
    clean_name = re.sub(r'["\'()@:]', " ", company_name or "").strip()
    q = f"{clean_name} {country} official website"
    items = await serper_google_search(q, api_key=api_key, mode="google_web", gl=gl, hl="en", num=10)
    for it in items:
        dom = it.get("domain") or ""
        if dom and not is_blocked_platform(dom):
            return it
    return None
