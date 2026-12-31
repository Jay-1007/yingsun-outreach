import asyncio
import re
import smtplib
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import dns.resolver
import httpx
from bs4 import BeautifulSoup

from .database import extract_registrable_domain, get_setting, is_public_mail_domain
from .net_helper import build_compatible_ssl_context, ensure_public_host, public_only_transport, smart_http_request

# 平台站与无效黄页域名黑名单（0 Token 直接跳过）
PLATFORM_BLOCKLIST = {
    "alibaba.com", "1688.com", "aliexpress.com", "made-in-china.com", "globalsources.com",
    "amazon.com", "amazon.de", "amazon.co.uk", "amazon.es", "amazon.fr", "amazon.pl", "amazon.com.mx", "amazon.sa", "amazon.ae",
    "temu.com", "ebay.com", "ebay.de", "etsy.com", "walmart.com", "allegro.pl", "mercadolibre.com.mx",
    "facebook.com", "instagram.com", "linkedin.com", "youtube.com", "pinterest.com", "pinterest.de",
    "tiktok.com", "twitter.com", "x.com", "wikipedia.org", "yelp.com", "tripadvisor.com", "archive.org",
    "europages.com", "europages.de", "kompass.com", "wlw.de", "gelbeseiten.de", "panoramafirm.pl",
    "paginasamarillas.es", "seccionamarilla.com.mx", "thomasnet.com", "indiamart.com", "ec21.com",
    "dhgate.com", "shein.com", "faire.com", "google.com", "apple.com", "microsoft.com",
    "freshdi.com", "globalimporter.net", "go4worldbusiness.com", "tradekey.com", "tradeindia.com",
    "exportersindia.com", "tradewheel.com", "ecplaza.net", "hktdc.com", "cantonfair.org.cn",
    "diytrade.com", "yellowpages.com", "dnb.com", "zoominfo.com", "crunchbase.com",
    "rocketreach.co", "apollo.io", "hunter.io", "lusha.com", "signalhire.com", "contactout.com", "lnkd.in", "linktr.ee",
    "volza.com", "panjiva.com", "importgenius.com", "zauba.com", "tradeatlas.com", "noon.com",
    "empik.com", "ceneo.pl", "olx.pl", "morele.net", "castorama.pl", "leroymerlin.pl", "obi.pl", "allegro.com",
}

# 强主权专属国别顶级域名（不含 .com/.net/.org/.co/.io/.ai 等国际通用后缀），用于防止单国任务混入他国公司
STRICT_COUNTRY_CCTLDS: Dict[str, str] = {
    ".sa": "沙特阿拉伯", ".ae": "阿联酋", ".qa": "卡塔尔", ".kw": "科威特", ".om": "阿曼", ".bh": "巴林",
    ".eg": "埃及", ".jo": "约旦", ".lb": "黎巴嫩", ".tr": "土耳其", ".il": "以色列", ".ir": "伊朗",
    ".pk": "巴基斯坦", ".in": "印度", ".bd": "孟加拉国", ".lk": "斯里兰卡",
    ".cn": "中国", ".hk": "中国香港", ".tw": "中国台湾", ".jp": "日本", ".kr": "韩国",
    ".vn": "越南", ".th": "泰国", ".id": "印尼", ".my": "马来西亚", ".sg": "新加坡", ".ph": "菲律宾",
    ".au": "澳大利亚", ".nz": "新西兰", ".ru": "俄罗斯", ".by": "白俄罗斯", ".kz": "哈萨克斯坦",
    ".de": "德国", ".pl": "波兰", ".fr": "法国", ".it": "意大利", ".es": "西班牙", ".nl": "荷兰",
    ".uk": "英国", ".be": "比利时", ".ch": "瑞士", ".at": "奥地利", ".se": "瑞典", ".no": "挪威",
    ".dk": "丹麦", ".fi": "芬兰", ".pt": "葡萄牙", ".cz": "捷克", ".ro": "罗马尼亚", ".hu": "匈牙利", ".gr": "希腊",
    ".br": "巴西", ".mx": "墨西哥", ".cl": "智利", ".ar": "阿根廷", ".pe": "秘鲁", ".uy": "乌拉圭",
    ".ca": "加拿大", ".us": "美国", ".za": "南非", ".ng": "尼日利亚", ".ke": "肯尼亚", ".ma": "摩洛哥",
}

FAKE_EMAIL_DOMAINS = {
    "sentry.io", "sentry-next.wixpress.com", "sentry.wixpress.com", "wixpress.com",
    "example.com", "example.org", "example.net", "mail.example.com", "example.co.uk", "example.de", "example.pl", "example.com.br",
    "domain.com", "domainname.com", "yourdomain.com", "yourwebsite.com", "website.com", "site.com",
    "company.com", "yourcompany.com", "companyname.com", "business.com",
    "email.com", "myemail.com", "sample.com", "placeholder.com", "yoursite.com",
    "email.com.br", "seuemail.com.br", "empresa.com.br", "exemplo.com.br", "dominio.com.br", "site.com.br",
    "ejemplo.com", "correo.com", "tuempresa.com", "empresa.com", "domena.pl", "firma.pl", "twojafirma.pl",
    "beispiel.de", "musterfirma.de", "muster.de",
    "test.com", "testmail.com", "abc.com", "xyz.com", "cloudflare.com", "wordpress.org",
}

# ==================== 全球官方/政府/司法/教育机构域名总库 ====================
# 1) 全球政府/司法/立法/市政/军警/教育/国际组织标准后缀正则
OFFICIAL_DOMAIN_REGEX = re.compile(
    r"(?:"
    r"\.(?:gov|gob|gouv|govt|edu|mil|int|nic)(?:\.|$)"
    r"|(?:^|\.)(?:gov|gob|gouv)\.[a-z]{2}$"
    r"|\.(?:ac|ed|go|lg|gv|sch|nhs|mod|police|parliament)\.[a-z]{2}$"
    r"|(?:^|\.)(?:go|gov|edu|mil|ac)\.[a-z]{2}$"
    r"|\.(?:jus|leg|mp|def)\.(?:br|pt)$"                  # 巴西/葡 司法法院/议会/检察院/公设辩护
    r"|(?:^|\.)(?:bip|um|ug|powiat|starostwo|urzad|sejm|senat|uodo|uokik|zus|nfz|policja)\.(?:[a-z0-9\-]+\.)*pl$"  # 波兰政务公开/市政/法院/隐私局/税务
    r"|(?:^|\.)(?:bund|justiz|polizei|finanzamt|zoll)\.(?:[a-z0-9\-]+\.)*(?:de|at|ch)$"  # 德/奥/瑞 联邦/司法/警务/税务/海关
    r"|(?:^|\.)(?:admin\.ch|europa\.eu|gc\.ca|rijksoverheid\.nl|overheid\.nl|rechtspraak\.nl|belastingdienst\.nl)$"
    r"|(?:^|\.)(?:governo|giustizia|interno|istruzione|garanteprivacy)\.it$"
    r"|(?:^|\.)(?:bel|pol|tsk|k12)\.tr$"                  # 土耳其市政/警务/军方/教育
    r"|(?:^|\.)(?:fgov|belgium)\.be$"
    r"|(?:^|\.)(?:justice|senat|assemblee-nationale|pref)\.fr$"
    r")",
    re.IGNORECASE,
)

# 2) 全球政府/法院/使领馆/监管局/行业协会等官方机构域名强特征词（仅匹配明确官署域名段，不误杀正常商贸公司）
OFFICIAL_DOMAIN_LABEL_TOKENS = {
    "gov", "gob", "gouv", "government", "ministry", "ministerio", "ministerium", "ministerstwo", "ministere",
    "parliament", "senate", "senado", "sejm", "bundestag", "consulate", "embassy", "ambasada", "botschaft",
    "municipality", "prefeitura", "ayuntamiento", "mairie", "rathaus", "gemeente", "comune", "urzad", "starostwo",
    "tribunal", "courthouse", "judiciary", "prosecutor", "procuradoria", "prokuratura", "justiz", "giustizia",
    "polizei", "policja", "police", "gendarmerie", "carabinieri", "customs", "aduana", "zoll", "receitafederal",
    "procon", "uodo", "uokik", "cnil", "aepd", "garanteprivacy", "autoriteitpersoonsgegevens", "sdaia", "sfda", "zatca",
    "unicef", "unesco", "wto", "who", "oecd", "europa",
}

# ==================== 全球全语种法务 / 隐私官 / 行政 / 系统邮箱总库 ====================
# 1) 独立词元精确匹配（按 . - _ + 数字拆词后精确命中，绝不误杀 atacado/comprador/procurement/chris 等正常商贸词！）
INVALID_EMAIL_EXACT_TOKENS = {
    # 全球数据隐私 / GDPR / 个人数据保护官（英/波/德/葡/西/法/意/荷/土/阿/北欧/中东欧）
    "dpo", "gdpr", "ccpa", "cpra", "pdpl", "pdpa", "pipeda", "lgpd", "lopd", "rgpd", "dsgvo", "kvkk",
    "rodo", "iod", "iodo", "ado", "dsb", "dpd", "rpd", "cil", "cnil", "aepd", "fg", "uodo", "arco",
    "privacy", "privacidade", "privacidad", "prywatnosc", "riservatezza", "gizlilik", "personvern", "dataskydd", "tietosuoja",
    "datenschutz", "dane", "ochrona", "donnees", "dados", "datos", "kisiselveri",
    "encarregado", "ouvidoria", "garante", "inspektor", "delegado",
    # 全球法务 / 律师 / 合规 / 监管 / 举报 / 知识产权 / 安全 / 投诉 / 催收
    "legal", "legale", "legales", "law", "lawyer", "lawyers", "attorney", "counsel", "litigation",
    "compliance", "ethics", "etica", "etik", "ethique", "integrity", "governance", "regulatory", "regulator",
    "whistleblower", "whistleblowing", "sygnalista", "sygnalisci", "hinweisgeber", "denuncia", "denuncias", "alerte",
    "juridico", "juridica", "juridique", "juridisch", "juridische", "prawny", "prawnik", "kancelaria", "radca", "adwokat",
    "recht", "rechtsanwalt", "rechtsabteilung", "anwalt", "kanzlei", "advogado", "advocacia", "abogado", "abogados",
    "avocat", "avvocato", "advocaat", "hukuk", "avukat", "qanuni", "contencioso", "contentieux", "contenzioso",
    "conformidade", "conformite", "conformita", "cumplimiento", "zgodnosc", "uyum",
    "audit", "internalaudit", "fraud", "antifraud", "sanctions", "dispute", "claims", "claim",
    "copyright", "trademark", "patent", "ip", "ipr", "dmca", "takedown", "abuse", "security", "infosec", "cybersecurity",
    "cert", "csirt", "soc", "noc", "phishing", "spam", "violation", "report", "complaints", "complaint", "shakwa",
    "reklamacje", "reklamacja", "reklamacao", "reclamacoes", "reclamaciones", "reclamation", "reclamations",
    "reklamation", "reclami", "reclamo", "skargi", "skarga", "zwroty", "zwrot", "quejas", "klachten", "klacht",
    "beschwerde", "beschwerden", "sikayet", "iade", "windykacja", "komornik", "inkasso", "mahnung", "cobranca", "cobranza", "cobranzas",
    "impressum", "procon",
    # 全球人事招聘（英/葡/西/德/波/法/意/荷/土）
    "hr", "rh", "rrhh", "ik", "jobs", "job", "career", "careers", "recruit", "recruiting", "recruitment",
    "talent", "talents", "talento", "hiring", "people", "staffing", "intern", "internship", "apply", "cv", "resume",
    "vagas", "trabalhe", "curriculo", "curriculos", "recrutamento", "selecao", "estagio",
    "karriere", "bewerbung", "bewerbungen", "personal", "stellen",
    "rekrutacja", "praca", "kadry", "kariera",
    "emploi", "emplois", "recrutement", "carriere", "carrieres", "stage", "candidature",
    "lavoro", "risorseumane", "vacatures", "werkenbij", "empleo", "seleccion", "kariyer",
    # 全球媒体公关 / 投资者关系 / 账单财务杂项（非采购）
    "pr", "press", "presse", "prensa", "imprensa", "stampa", "media", "comms", "communications",
    "investor", "investors", "ir", "shareholder", "sponsorship",
    "billing", "invoice", "invoices", "faktur", "faktury", "faktura", "rechnung", "rechnungen",
    "nf", "nfe", "boletos", "financeiro", "contabilidade", "ksiegowosc", "buchhaltung", "comptabilite", "contabilidad",
    # 系统自动 / 无回复 / 退订 / 运维网管 / 假占位词
    "noreply", "donotreply", "notreply", "automated", "automailer", "autoreply", "mailerdaemon",
    "bounce", "bounces", "unsubscribe", "optout", "postmaster", "webmaster", "hostmaster",
    "dns", "root", "sysadmin", "itsupport", "helpdesk", "servicedesk", "ticket", "tickets",
    "newsletter", "newsletters", "notification", "notifications", "notify", "alert", "alerts",
    "name", "yourname", "username", "user", "email", "youremail", "johndoe", "janedoe",
    "placeholder", "example", "sample", "test", "demo", "firstname", "lastname",
}

# 2) 长专属高危复合词（无歧义全子串拦截，专门抓连写或带前后缀的复合词如 dataprivacy@、sac_lgpd@、dzialprawny@、canaldenuncias@）
INVALID_EMAIL_CONTAINS = (
    # 隐私/GDPR 长复合词
    "privacy", "privacidade", "privacidad", "prywatnosc", "riservatezza", "gizlilik",
    "dataprotect", "datenschutz", "daneosobowe", "dane-osobowe", "dane.osobowe", "dane_osobowe",
    "ochronadanych", "ochrona-danych", "ochrona.danych", "ochrona_danych", "ochrona_danych",
    "dadospessoais", "protecaodedados", "protecaodados", "encarregado",
    "datospersonales", "protecciondedatos", "protecciondatos", "derechosarco",
    "donneespersonnelles", "protectiondesdonnees", "protectiondonnees", "vieprivee", "vie-privee",
    "datipersonali", "protezionedati", "tuteladati",
    "gegevensbescherming", "persoonsgegevens", "kisiselveri", "verisorumlusu",
    "personuppgifter", "dataskydd", "personvern", "tietosuoja", "ochranaudaju", "adatvedelem",
    "gdpr", "lgpd", "rodo", "dsgvo", "kvkk", "lopd", "rgpd", "pdpl",
    # 法务/律师/合规/举报/投诉 长复合词
    "whistleblow", "sygnalist", "hinweisgeber", "canaldedenuncia", "canaldenuncia",
    "juridico", "juridica", "juridique", "juridisch", "ufficiolegale", "asuntoslegales", "dzialprawny",
    "rechtsabteilung", "rechtsanwalt", "kancelaria", "advocacia", "avvocato", "abogado", "advogado", "attorney", "litigation",
    "generalcounsel", "compliance", "reklamacj", "reklamation", "reclamacao", "reclamaciones", "beschwerde",
    "ouvidoria", "windykacja", "inkasso", "takedown", "phishing", "antifraud", "infosec", "cybersecurity",
    # 招聘/公关/系统自动/账单 长复合词
    "noreply", "no-reply", "no_reply", "no.reply", "donotreply", "do-not-reply", "do_not_reply",
    "unsubscribe", "opt-out", "desinscription", "desabonnement", "abmeldung", "mailer-daemon", "mailerdaemon",
    "postmaster", "webmaster", "hostmaster", "newsletter", "notification", "helpdesk", "servicedesk",
    "recrutamento", "recrutement", "rekrutacja", "bewerbung", "curriculo", "trabalheconosco",
    "humanresources", "human-resources", "risorseumane", "insankaynaklari",
    "mediarelations", "buchhaltung", "ksiegowosc", "contabilidade", "comptabilite",
)

# 兼容旧引用保留导出名
INVALID_EMAIL_EXACT_LOCALS = INVALID_EMAIL_EXACT_TOKENS
INVALID_EMAIL_PREFIXES = INVALID_EMAIL_CONTAINS


def is_official_or_government_domain(url_or_domain: str) -> Optional[str]:
    """
    判断域名是否属于全球任意国家的政府/法院/警务/税务/海关/使领馆/教育/国际监管机构官方站点。
    命中返回中文原因，否则返回 None。
    """
    dom = extract_root_domain(url_or_domain)
    if not dom:
        return "无效空域名"
    if OFFICIAL_DOMAIN_REGEX.search(dom):
        return f"全球官方/政府/司法/教育机构域名 ({dom})"
    labels = [seg for seg in re.split(r"[.\-]+", dom) if seg]
    for seg in labels:
        if seg in OFFICIAL_DOMAIN_LABEL_TOKENS:
            return f"官方政府/司法/监管机构域名特征 ({seg})"
    return None


def get_invalid_email_reason(email_addr: str) -> Optional[str]:
    """
    统一检测邮箱是否属于全球假占位邮箱、官方政府/司法机构邮箱、法务/隐私数据官(DPO/IOD/ADO/DSB/KVKK/LGPD/RODO等)、
    人事招聘、媒体公关、投诉/催收/账单或系统自动无回复邮箱。
    命中返回清晰中文拦截原因，合法商贸邮箱返回 None。
    """
    em = (email_addr or "").strip().lower()
    if "@" not in em:
        return "邮箱格式缺失 @"
    local, _, dom = em.partition("@")
    if not local or not dom or "." not in dom:
        return "邮箱域名格式无效"
    if dom in FAKE_EMAIL_DOMAINS:
        return f"假占位测试域名 ({dom})"
    off_reason = is_official_or_government_domain(dom)
    if off_reason:
        return off_reason

    # 1. 长无歧义高危复合词全子串匹配
    for kw in INVALID_EMAIL_CONTAINS:
        if kw in local:
            return f"法务/隐私/行政或系统邮箱关键词 ({kw})"

    # 2. 按分隔符与数字拆词后的独立词元精确匹配（零误杀正常商贸前缀！）
    tokens = [t for t in re.split(r"[.\-_+\d]+", local) if t]
    for tok in tokens:
        if tok in INVALID_EMAIL_EXACT_TOKENS:
            return f"法务/隐私/人事/官方或无效角色邮箱 ({tok})"
    if local in INVALID_EMAIL_EXACT_TOKENS:
        return f"法务/隐私/人事/官方或无效角色邮箱 ({local})"
    return None


def is_invalid_email_address(email_addr: str) -> bool:
    return get_invalid_email_reason(email_addr) is not None

# 采购 / 进口 / 供应商管理 / 决策层前缀词（多语种覆盖：英/葡/西/德/波/法/意 —— 仅此类一手精准邮箱可评 A 级！）
BUYER_KEYWORDS = (
    "purchas", "buyer", "buying", "sourcing", "procure", "supplier", "merchandising",
    "compras", "comprador", "importacao", "importacoes", "importaciones", "suprimentos", "fornecedor",  # 葡语/西语：采购/进口/供应链/供应商通道
    "einkauf", "beschaffung", "lieferant",                                             # 德语：采购/供应商对接
    "zakupy", "dostawc",                                                               # 波兰语：采购/供应商
    "achats", "approvisionnement", "fournisseur",                                      # 法语：采购
    "acquisti", "fornitori",                                                           # 意大利语：采购
    "founder", "director", "diretoria", "diretor", "gerencia", "geschaeftsfuehr", "zarzad",
)
# 短词或容易出现在公司名里的词，必须独立成词才算（避免 importadoraxyz@、oceola@、kingford.gf1 之类误判成采购）
BUYER_EXACT_WORDS = {
    "gf", "ceo", "owner", "president", "presidente", "socio", "import", "imports", "importer", "importation",
    "importacion", "importexport", "supply", "supplychain", "vendor", "vendors",
}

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

# 限定长度并只从词头开始找：有的网页夹着几十万字符的长串，不加限制会反复回溯几分钟，把所有账号一起卡住
EMAIL_REGEX = re.compile(r"(?<![a-zA-Z0-9._%+\-])[a-zA-Z0-9._%+\-]{1,64}@[a-zA-Z0-9.\-]{1,190}\.[a-zA-Z]{2,12}")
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
    # 拦截全球所有国家的政府、司法法院、警务税务、使领馆、教育机构及隐私监管局官方站点
    if is_official_or_government_domain(dom):
        return True
    return False


def is_conflicting_country_cctld(domain_or_url: str, target_country: str) -> Optional[str]:
    """
    检查域名是否属于【其他国家】的专属国别顶级域名（例如沙特任务搜到 .in 印度 / .ae 阿联酋 / .cn 中国 / .tr 土耳其）。
    命中冲突时返回对方国家中文名，否则返回 None。
    """
    tc = (target_country or "").strip()
    if not tc:
        return None
    dom = extract_root_domain(domain_or_url)
    if not dom or "." not in dom:
        return None
    tld = "." + dom.rsplit(".", 1)[-1].lower()
    owner_country = STRICT_COUNTRY_CCTLDS.get(tld)
    if not owner_country:
        return None
    if owner_country == tc or tc in owner_country or owner_country in tc:
        return None
    return owner_country


def is_exporter_seo_article_or_competitor(url: str, title: str, snippet: str = "") -> Optional[str]:
    """0-Token 拦截外贸出口同行专门写的英文 SEO 软文/博客（如 Manufacturer India for Saudi Arabia / How ... in Saudi Arabia）"""
    u_low = (url or "").lower()
    t_low = (title or "").lower()
    blob = f"{t_low} {(snippet or '').lower()}"

    if re.search(r"/(?:blog|blogs|news|article|articles|insights|post|posts|guides?)/", u_low):
        if any(k in blob for k in ("manufacturer", "factory", "supplier", "exporter", "china", "india", "how ", "top 10", "best ")):
            return "外贸同行英文SEO博客/软文页"

    if re.search(r"\b(?:manufacturer|factory|exporter|supplier)\s+(?:in\s+)?(?:china|india|turkey|vietnam|pakistan)\b", blob):
        return "中/印/土等国出口制造工厂SEO页"
    if re.search(r"\b(?:china|chinese|indian|turkish)\s+(?:manufacturer|factory|supplier|exporter)\b", blob):
        return "中/印/土等国出口制造工厂"
    if re.search(r"\b(?:manufacturer|supplier|exporter)\s+(?:india|china|turkey)\s+for\b", blob):
        return "他国出口制造工厂针对目标国的SEO页"
    return None


def check_chinese_competitor_signals(text: str, custom_excludes: str = "", phone_whatsapp: str = "") -> Optional[str]:
    """检测网页是否明显为中国出口同行或包含排除词，返回命中原因，未命中返回 None"""
    low = (text or "").lower()
    ph = (phone_whatsapp or "").strip()

    if re.search(r"(?:^|\D)(?:\+?86|0086)[\s.\-]*1[3-9]\d{9}(?:\D|$)", f"{ph} {low}"):
        return "检测到中国大陆 +86 手机号"
    if re.search(r"(?:^|\D)(?:\+?86|0086)[\s.\-]+(?:0?[1-9]\d{1,2}[\s.\-]?)?\d{7,8}(?:\D|$)", f"{ph} {low}"):
        return "检测到 +86 中国电话区号"

    cn_signals = [
        ("+86-", "检测到 +86 中国电话区号"),
        ("+86 ", "检测到 +86 中国电话区号"),
        ("0086-", "检测到 0086 中国电话区号"),
        ("icp备", "检测到中国大陆 ICP 网站备案"),
        ("公网安备", "检测到中国大陆公安备案"),
        ("beian.miit.gov.cn", "检测到中国工信部备案链接"),
        ("xiamen", "检测到厦门同行工厂地址"),
        ("fujian", "检测到福建工厂地址"),
        ("yiwu", "检测到义乌同行特征"),
        ("qingdao", "检测到青岛同行特征"),
        ("ningbo", "检测到宁波同行特征"),
        ("taizhou", "检测到台州同行特征"),
        ("wenzhou", "检测到温州同行特征"),
        ("jinhua", "检测到金华同行特征"),
        ("linyi", "检测到临沂同行特征"),
        ("shenzhen", "检测到深圳同行特征"),
        ("guangzhou", "检测到广州同行特征"),
        ("dongguan", "检测到东莞同行特征"),
        ("foshan", "检测到佛山同行特征"),
        ("shantou", "检测到汕头同行特征"),
        ("chaozhou", "检测到潮州同行特征"),
        ("zhejiang", "检测到浙江工厂地址"),
        ("guangdong", "检测到广东工厂地址"),
        ("shandong", "检测到山东工厂地址"),
        ("jiangsu", "检测到江苏工厂地址"),
        ("manufacturer in china", "检测到中国制造工厂自述"),
        ("factory in china", "检测到中国工厂自述"),
        ("china factory", "检测到中国工厂自述"),
        ("china manufacturer", "检测到中国制造厂自述"),
        ("leading manufacturer from china", "检测到中国出口工厂自述"),
        ("based in china", "检测到总部位于中国"),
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
_port25_timeout_streak: int = 0
_port25_blocked: bool = False


def _smtp_rcpt_probe(mx_host: str, target_email: str) -> Optional[bool]:
    """
    尝试 2.5 秒超时的轻量 SMTP RCPT TO 探活（仅在后台线程池执行，绝不阻塞主事件循环）：
    - 若目标服务器明确返回 550~559 硬拒绝（查无此人），返回 False 精准剔除；
    - 若返回 250/251 接受，返回 True；
    - 若云服务器机房封禁出站 25 端口（连续 2 次超时），自动熔断跳过 25 端口探活改由 DNS MX 极速兜底，避免无意义干等！
    """
    global _port25_timeout_streak, _port25_blocked
    if _port25_blocked:
        return None
    try:
        ensure_public_host(mx_host, 25)  # MX 记录由对方域名决定，可能指向内网
        with smtplib.SMTP(host=mx_host, port=25, timeout=2.5) as smtp:
            _port25_timeout_streak = 0
            smtp.ehlo_or_helo_if_needed()
            code_m, _ = smtp.mail("verify@check-mx-probe.org")
            if code_m >= 500:
                return None
            code_r, _ = smtp.rcpt(target_email)
            if 550 <= code_r <= 559:
                return False
            if 200 <= code_r < 300:
                return True
    except (TimeoutError, OSError):
        _port25_timeout_streak += 1
        if _port25_timeout_streak >= 2:
            _port25_blocked = True
        return None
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
    bonus = 15 if (site_domain and extract_registrable_domain(dom) == extract_registrable_domain(site_domain)) else 0

    if any(kw in local for kw in BUYER_KEYWORDS) or BUYER_EXACT_WORDS & set(re.split(r"[^a-z]+", local)):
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
        # 自动剥离网页排版导致黏连在邮箱前缀开头的 6 位以上电话号码（如 0500549990contact@alaasimah.com -> contact@alaasimah.com）
        m_phone_glue = re.match(r"^\d{6,16}([a-z][a-z0-9._\-]{1,40})$", local)
        if m_phone_glue and dom:
            local = m_phone_glue.group(1)
            em = f"{local}@{dom}"
            if em in seen:
                continue
        if is_invalid_email_address(em):
            continue
        seen.add(em)
        role, priority = classify_email_role(em, site_domain)
        candidates.append({"email": em, "role": role, "priority": priority})

    candidates.sort(key=lambda x: x["priority"], reverse=True)
    return candidates


def extract_emails_from_html(html: str) -> List[str]:
    # 先还原常见防爬混淆写法，如 info [at] domain.de / info(at)domain.de
    normalized = re.sub(r"\s{0,10}[\[\(]\s{0,10}at\s{0,10}[\]\)]\s{0,10}", "@", html, flags=re.IGNORECASE)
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


MAX_PAGE_BYTES = 2 * 1024 * 1024  # 正常企业官网远小于此；超出部分直接丢弃，防止超大页面占满内存
PAGE_TOTAL_SECONDS = 40  # 单个网页的总时限，防止对方服务器一点点吐数据把整条队列拖住


async def _get_page(client: httpx.AsyncClient, url: str) -> httpx.Response:
    """下载网页但最多只读 MAX_PAGE_BYTES；非文本内容（图片、安装包等）不下载正文"""
    async with client.stream("GET", url) as resp:
        ctype = resp.headers.get("content-type", "").lower()
        chunks: List[bytes] = []
        size = 0
        if not ctype or any(k in ctype for k in ("text", "html", "xml", "json")):
            async for chunk in resp.aiter_bytes():
                chunks.append(chunk[: MAX_PAGE_BYTES - size])
                size += len(chunks[-1])
                if size >= MAX_PAGE_BYTES:
                    break
        headers = [(k, v) for k, v in resp.headers.multi_items() if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
        return httpx.Response(resp.status_code, headers=headers, content=b"".join(chunks), request=resp.request)


def _parse_page(html: str, page_url: str, site_domain: str, root_url: str) -> Dict[str, Any]:
    """解析一个网页：标题、邮箱、电话、值得继续看的站内链接、正文。耗 CPU，由调用方放到线程里执行，不阻塞其他账号"""
    html = re.sub(r"data:[\w/+.\-]+;base64,[A-Za-z0-9+/=]+", "", html)  # 内嵌图片往往占大网页的绝大部分，先去掉再解析
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.string.strip()[:120] if soup.title and soup.title.string else ""
    emails = extract_emails_from_html(html)
    phone = extract_whatsapp_or_phone(html, soup)

    # 挑选值得穿透的子链接（最高优先：供应商采购通道 seja-fornecedor / compras / proveedores / impressum / fale-conosco）
    sub_urls: List[str] = []
    seen_sub = {page_url.rstrip("/"), root_url.rstrip("/")}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        anchor_txt = (a.get_text(" ", strip=True) or "")[:50]
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        try:
            full_u = urljoin(page_url, href)
        except ValueError:
            continue  # 网页里写坏的链接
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
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    return {"title": title, "emails": emails, "phone": phone, "sub_urls": sub_urls, "text": text}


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

    ssl_ctx = build_compatible_ssl_context(verify=False)
    async with httpx.AsyncClient(
        timeout=13.0,
        follow_redirects=True,
        verify=ssl_ctx,
        transport=public_only_transport(ssl_ctx),
        headers=headers,
    ) as client:
        resp = None
        home_html = ""
        last_err = ""
        # 优先尝试根域名首页，若遇 403/404 则自动回退尝试原始搜索内页 URL
        try_urls = [root_url] if root_url.rstrip("/") == url.rstrip("/") else [root_url, url]
        for try_u in try_urls:
            try:
                r = await asyncio.wait_for(_get_page(client, try_u), PAGE_TOTAL_SECONDS)
                if r.status_code < 400 and r.text:
                    resp = r
                    home_html = r.text
                    break
                last_err = f"HTTP {r.status_code}"
            except Exception as exc:
                last_err = str(exc) or "打开超时"

        if resp is None:
            return {"reachable": False, "error": last_err or "无法访问"}

        home = await asyncio.to_thread(_parse_page, home_html, str(resp.url), site_domain, root_url)
        site_title = home["title"]
        all_raw_emails.extend(home["emails"])
        phone_wa = home["phone"]
        collected_texts.append(f"[首页标题: {site_title}] {home['text'][:2500]}")

        for sub_u in home["sub_urls"][:4]:
            try:
                s_resp = await asyncio.wait_for(_get_page(client, sub_u), PAGE_TOTAL_SECONDS)
                if s_resp.status_code < 400 and s_resp.text:
                    sub = await asyncio.to_thread(_parse_page, s_resp.text, str(s_resp.url), site_domain, root_url)
                    all_raw_emails.extend(sub["emails"])
                    phone_wa = phone_wa or sub["phone"]
                    contact_person = contact_person or extract_impressum_person(sub["text"])
                    collected_texts.append(f"[子页 {sub_u}]: {sub['text'][:1000]}")
            except Exception:
                continue

    ranked = clean_and_rank_emails(all_raw_emails, site_domain)
    valid_emails = []
    for item in ranked[:6]:
        if await asyncio.to_thread(verify_email_mx, item["email"]):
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


class SerperAccountError(RuntimeError):
    """Serper 额度用完或 Key 无效：继续换词搜索也不会成功，必须停下来提醒用户"""


def _check_serper_account(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    detail = (resp.text or "")[:200].strip()
    low = detail.lower()
    if "credit" in low or "quota" in low or resp.status_code == 402:
        raise SerperAccountError(f"Serper 搜索额度已用完 (HTTP {resp.status_code}: {detail})")
    if resp.status_code in (401, 403) or "unauthorized" in low or "api key" in low:
        raise SerperAccountError(f"Serper Key 无效或已停用 (HTTP {resp.status_code}: {detail})")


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

    proxy_cfg = get_setting("gemini_proxy", "").strip()
    if mode == "google_maps":
        clean_map_q = _sanitize_query_for_serper_free_tier(query) or query
        payload: Dict[str, Any] = {"q": clean_map_q, "gl": gl, "hl": hl}
        if start_page > 1:
            payload["page"] = start_page
        resp = await smart_http_request("POST", "https://google.serper.dev/places", proxy_setting=proxy_cfg, timeout=18.0, headers=headers, json=payload)
        _check_serper_account(resp)
        if resp.status_code == 400:
            resp = await smart_http_request("POST", "https://google.serper.dev/places", proxy_setting=proxy_cfg, timeout=18.0, headers=headers, json={"q": clean_map_q, "gl": gl})
            _check_serper_account(resp)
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

            resp = await smart_http_request("POST", "https://google.serper.dev/search", proxy_setting=proxy_cfg, timeout=18.0, headers=headers, json=payload)
            _check_serper_account(resp)
            if resp.status_code == 400:
                # 免费账号拒绝了复杂语法（引号/排除符/翻页等），立即清洗为纯自然搜索词自动无感重试
                fallback_q = _sanitize_query_for_serper_free_tier(active_q)
                if not fallback_q:
                    break
                active_q = fallback_q
                retry_payload: Dict[str, Any] = {"q": active_q, "gl": gl, "num": safe_num}
                if page_no > 1:
                    retry_payload["page"] = page_no
                resp = await smart_http_request("POST", "https://google.serper.dev/search", proxy_setting=proxy_cfg, timeout=18.0, headers=headers, json=retry_payload)
                _check_serper_account(resp)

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


def _brand_label(domain: str) -> str:
    """取主域名里的品牌部分：shop.alpha-casa.com.br -> alphacasa"""
    return re.sub(r"[^a-z0-9]", "", extract_registrable_domain(domain).split(".")[0])


def is_email_of_company(email_addr: str, site_domain: str, official_emails: Optional[List[str]] = None) -> bool:
    """
    搜索引擎摘要里常混着别家公司的邮箱，只认与这家客户有关联的：
    同一主域名、同品牌不同后缀（集团域名）、官网上公布过的域名，或名称里带品牌的公共邮箱。
    """
    local, _, dom = (email_addr or "").strip().lower().partition("@")
    if not local or not dom:
        return False
    brand, mail_brand = _brand_label(site_domain), _brand_label(dom)
    if is_public_mail_domain(dom):
        return len(brand) >= 4 and brand in re.sub(r"[^a-z0-9]", "", local)
    if extract_registrable_domain(dom) == extract_registrable_domain(site_domain) or (len(brand) >= 3 and brand == mail_brand):
        return True
    if min(len(brand), len(mail_brand)) >= 5 and (brand in mail_brand or mail_brand in brand):
        return True
    return extract_registrable_domain(dom) in {
        extract_registrable_domain(e.split("@")[-1]) for e in official_emails or [] if "@" in e
    }


async def deep_hunt_emails_via_google(
    domain: str, api_key: str, gl: str = "us", official_emails: Optional[List[str]] = None
) -> List[Dict[str, Any]]:
    """
    全网猎头补刀大招（兼容 Serper 免费账号规则，不使用被免费层拦截的 @ / OR / 引号算子）。
    只返回确属这家客户的邮箱；Serper 额度用完或 Key 失效时抛出 SerperAccountError。
    """
    if not domain or not api_key:
        return []
    headers = {"X-API-KEY": api_key.strip(), "Content-Type": "application/json"}
    queries_try = [
        f"{domain} email compras importacao purchasing einkauf contato",
        f"{domain} email contact info",
    ]
    raw_found: List[str] = []
    proxy_cfg = get_setting("gemini_proxy", "").strip()

    try:
        for q in queries_try:
            resp = await smart_http_request(
                "POST",
                "https://google.serper.dev/search",
                proxy_setting=proxy_cfg,
                timeout=14.0,
                headers=headers,
                json={"q": q, "gl": gl, "num": 10},
            )
            _check_serper_account(resp)
            if resp.status_code == 200:
                for item in resp.json().get("organic", []):
                    blob = f"{item.get('title', '')} {item.get('snippet', '')}"
                    raw_found.extend(
                        e for e in extract_emails_from_html(blob) if is_email_of_company(e, domain, official_emails)
                    )
            if raw_found:
                break
    except SerperAccountError:
        raise
    except Exception:
        return []

    ranked = clean_and_rank_emails(raw_found, domain)
    verified = []
    for it in ranked[:6]:
        if await asyncio.to_thread(verify_email_mx, it["email"]):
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
