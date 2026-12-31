import csv
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import openpyxl

from .database import is_public_mail_domain
from .scraper import (
    classify_email_role,
    extract_emails_from_html,
    extract_root_domain,
    is_blocked_platform,
    is_invalid_email_address,
)

# 海关提单原表中常见的国际货代 / 船公司 / 银行抬头（直接本地秒踢，不浪费搜索和 AI 额度）
LOGISTICS_AND_BANK_KEYWORDS = (
    "EXPEDITORS", "KUEHNE", "NAGEL", "SCHENKER", "DHL ", "FEDEX", "UPS SUPPLY",
    "DSV ", "MAERSK", "CMA CGM", "HAPAG", "COSCO", "MSC MEDITERRANEAN",
    "LOGISTICS", "LOGISTICA", "FREIGHT", "FORWARDING", "FORWARDER", "SPEDITION",
    "CUSTOMS BROKER", "CARGO", "SHIPPING LINE", "TRANSPORTES", "TO THE ORDER",
    "BANK OF ", "HSBC ", "CITIBANK", "WELLS FARGO", "CHASE BANK",
)

# 每组按优先级排列：排在前面的叫法先匹配
COMPANY_COL_ALIASES = (
    "importer", "consignee", "采购商", "进口商", "收货人", "公司名称", "企业名称", "公司", "企业", "company",
    "employer", "organization", "organisation", "客户名称", "国外买家", "买家", "客户",
    "buyer", "purchaser", "customer", "notify",
)
COUNTRY_COL_ALIASES = (
    "country", "国家", "nation", "目的国", "采购国", "进口国", "dest", "market", "地区", "所在地", "location",
)
PRODUCT_COL_ALIASES = (
    "product", "goods", "description", "commodity", "hs_desc", "item",
    "商品", "产品", "货物描述", "品名", "海关编码描述",
)
WEBSITE_COL_ALIASES = ("website", "官网", "网站", "网址", "domain", "域名", "homepage", "web")
# 「URL」「链接」这类叫法说不准是不是官网，要和邮箱后缀对得上才采用
LINK_COL_ALIASES = ("url", "link", "链接")
EMAIL_COL_ALIASES = ("email", "e-mail", "mail", "邮箱", "电子邮件", "邮件")
CONTACT_COL_ALIASES = ("contact", "full name", "fullname", "联系人", "姓名", "名字", "buyer name", "customer name")
TITLE_COL_ALIASES = ("title", "position", "designation", "职位", "职务", "岗位", "头衔", "role")

_LINK_WORDS = ("url", "link", "website", "domain", "网址", "链接", "官网", "网站", "领英", "主页", "facebook", "instagram")
_MAIL_PHONE_WORDS = ("mail", "邮", "phone", "tel", "mobile", "whatsapp", "fax", "电话", "手机", "传真")
_SELLER_WORDS = ("supplier", "shipper", "exporter", "origin", "供应商", "出口", "发货", "原产", "起运")
_COMPANY_ATTR_WORDS = ("size", "industry", "type", "address", "country", "description", "规模", "行业", "类型", "地址", "国家", "简介")
_TITLE_WORDS = ("title", "position", "designation", "职位", "职务", "岗位", "头衔")
_CONTACT_ATTR_WORDS = ("contacted", "status", "date", "country", "note", "状态", "日期", "时间", "国家", "备注")

# 职位里出现这些词，说明就是采购或能拍板的人（同时管别的部门也算）
_BUYER_TITLE_RE = re.compile(
    r"purchas|buyer|buying|sourcing|procure|merchandis|compras|comprador|einkauf|zakup|achats|acquist|founder"
    r"|\b(?:category|categories|import\w*|supply chain|owner|co-?owner|ceo|(?<!vice )president|managing director|acheteu\w+|ink[oö]p\w*|indk[oø]b\w*)\b"
    r"|采购|买手|进口|供应链|品类|老板|总经理|创始人|董事长",
    re.IGNORECASE,
)

# 明显不管采购的部门：请对方转给采购；其余名单联系人都是用户自己挑的，直接写给本人
_OTHER_DEPT_TITLE_RE = re.compile(
    r"\b(?:hr|human resources|people|talent|recruit\w*|marketing|sales|account(?:s|ant|ing)?|financ\w*|legal|lawyer|it|software|engineer\w*|developer"
    r"|customer (?:service|care|support)|communications?|public relations|store manager|warehouse|designer|assistant)\b"
    r"|人事|人力|招聘|市场|销售|财务|法务|客服|技术|设计|仓库|行政|助理",
    re.IGNORECASE,
)

# 联系人一栏里写的其实是公司名（海关表的 Buyer Name 常是公司），不能拿来称呼人
_COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:llc|inc|corp|corporation|company|co|ltd|limited|gmbh|ag|bv|srl|spa|sa|sas|ltda|plc|group|trading|imports?|stores?)\b|公司|集团|\d",
    re.IGNORECASE,
)

# 写进线索摘要的标记：说明这个邮箱是用户名单里给的具体联系人，后面不能换成官网的公用邮箱
TABLE_CONTACT_MARK = "名单自带联系人"

# 国家的外文写法统一成软件内部用的中文名，否则评级时会把「Germany」和「德国」当成两个国家而误淘汰
_COUNTRY_NAMES: Dict[str, str] = {
    "德国": "germany|deutschland|alemania|de|deu|ger", "波兰": "poland|polska|pl|pol", "西班牙": "spain|españa|espana|es|esp",
    "墨西哥": "mexico|méxico|mx|mex", "美国": "united states|united states of america|usa|us|u.s.|u.s.a.|america|estados unidos",
    "英国": "united kingdom|uk|u.k.|gb|gbr|great britain|britain|england|scotland|wales|northern ireland",
    "法国": "france|fr|fra", "意大利": "italy|italia|it|ita", "荷兰": "netherlands|the netherlands|holland|nederland|nl|nld",
    "巴西": "brazil|brasil|br|bra", "智利": "chile|cl|chl", "哥伦比亚": "colombia|co|col", "阿根廷": "argentina|ar|arg",
    "秘鲁": "peru|perú|pe|per", "沙特阿拉伯": "saudi arabia|kingdom of saudi arabia|ksa|saudi|sa|sau|沙特",
    "阿联酋": "united arab emirates|uae|u.a.e.|emirates|dubai|abu dhabi|ae|are|迪拜", "澳大利亚": "australia|au|aus|澳洲",
    "加拿大": "canada|ca|can", "俄罗斯": "russia|russian federation|ru|rus", "日本": "japan|jp|jpn",
    "土耳其": "turkey|türkiye|turkiye|tr|tur", "韩国": "south korea|korea|republic of korea|korea, republic of|kr|kor",
    "越南": "vietnam|viet nam|vn|vnm", "泰国": "thailand|th|tha", "印尼": "indonesia|id|idn|印度尼西亚",
    "马来西亚": "malaysia|my|mys", "卡塔尔": "qatar|qa|qat", "科威特": "kuwait|kw|kwt", "阿曼": "oman|om|omn",
    "埃及": "egypt|eg|egy", "巴林": "bahrain|bh|bhr", "约旦": "jordan|jo|jor", "黎巴嫩": "lebanon|lb|lbn",
    "以色列": "israel|il|isr", "伊拉克": "iraq|iq|irq", "伊朗": "iran|ir|irn", "比利时": "belgium|belgië|belgique|be|bel",
    "奥地利": "austria|österreich|at|aut", "瑞士": "switzerland|schweiz|suisse|ch|che", "捷克": "czech republic|czechia|cz|cze",
    "匈牙利": "hungary|hu|hun", "瑞典": "sweden|sverige|se|swe", "丹麦": "denmark|danmark|dk|dnk", "挪威": "norway|norge|no|nor",
    "芬兰": "finland|suomi|fi|fin", "冰岛": "iceland|is|isl", "爱尔兰": "ireland|republic of ireland|ie|irl",
    "葡萄牙": "portugal|pt|prt", "希腊": "greece|gr|grc", "罗马尼亚": "romania|ro|rou", "保加利亚": "bulgaria|bg|bgr",
    "斯洛伐克": "slovakia|sk|svk", "斯洛文尼亚": "slovenia|si|svn", "克罗地亚": "croatia|hr|hrv", "塞尔维亚": "serbia|rs|srb",
    "立陶宛": "lithuania|lt|ltu", "拉脱维亚": "latvia|lv|lva", "爱沙尼亚": "estonia|ee|est", "乌克兰": "ukraine|ua|ukr",
    "白俄罗斯": "belarus|by|blr", "哈萨克斯坦": "kazakhstan|kz|kaz", "乌兹别克斯坦": "uzbekistan|uz|uzb", "塞浦路斯": "cyprus|cy|cyp",
    "马耳他": "malta|mt|mlt", "卢森堡": "luxembourg|lu|lux", "厄瓜多尔": "ecuador|ec|ecu", "乌拉圭": "uruguay|uy|ury",
    "巴拉圭": "paraguay|py|pry", "玻利维亚": "bolivia|bo|bol", "委内瑞拉": "venezuela|ve|ven", "巴拿马": "panama|panamá|pa|pan",
    "哥斯达黎加": "costa rica|cr|cri", "危地马拉": "guatemala|gt|gtm", "多米尼加": "dominican republic|do|dom",
    "萨尔瓦多": "el salvador|sv|slv", "洪都拉斯": "honduras|hn|hnd", "波多黎各": "puerto rico|pr|pri",
    "摩洛哥": "morocco|maroc|ma|mar", "阿尔及利亚": "algeria|dz|dza", "突尼斯": "tunisia|tn|tun", "南非": "south africa|za|zaf|rsa",
    "尼日利亚": "nigeria|ng|nga", "肯尼亚": "kenya|ke|ken", "加纳": "ghana|gh|gha", "坦桑尼亚": "tanzania|tz|tza",
    "埃塞俄比亚": "ethiopia|et|eth", "新加坡": "singapore|sg|sgp", "菲律宾": "philippines|the philippines|ph|phl",
    "印度": "india|in|ind", "巴基斯坦": "pakistan|pk|pak", "孟加拉国": "bangladesh|bd|bgd|孟加拉", "斯里兰卡": "sri lanka|lk|lka",
    "柬埔寨": "cambodia|kh|khm", "缅甸": "myanmar|mm|mmr", "新西兰": "new zealand|nz|nzl", "中国": "china|cn|chn|中国大陆",
    "中国香港": "hong kong|hk|hkg|香港", "中国台湾": "taiwan|tw|twn|台湾", "中国澳门": "macau|macao|mo|mac|澳门",
}
_COUNTRY_LOOKUP: Dict[str, str] = {}
for _cn, _names in _COUNTRY_NAMES.items():
    for _name in (_cn, *_names.split("|")):
        _COUNTRY_LOOKUP[_name] = _cn


def normalize_country(raw: str) -> str:
    """
    「Germany」「Berlin, Germany」「德国（柏林）」都统一成「德国」。
    认不出时返回空串，由 AI 看官网自己判断，避免被当成跨国公司误淘汰。
    """
    text = re.sub(r"\s+", " ", raw or "").strip()
    if not text:
        return ""
    hit = _COUNTRY_LOOKUP.get(text.lower())
    if hit:
        return hit
    parts = [p.strip().lower() for p in re.split(r"[,，/|()（）;；、]|\s-\s", text) if p.strip()]
    for part in reversed(parts):
        # 两三个字母的缩写只在单独一格时才认，「Los Angeles, CA」里的 CA 是加州不是加拿大
        if len(part) > 3 or not part.isascii() or part in ("usa", "uae", "ksa", "uk"):
            hit = _COUNTRY_LOOKUP.get(part)
            if hit:
                return hit
    return next((cn for cn in sorted(_COUNTRY_NAMES, key=len, reverse=True) if cn in text), "")


def is_logistics_or_bank(company_name: str) -> Tuple[bool, str]:
    up = (company_name or "").upper().strip()
    if len(up) < 3 or up in ("N/A", "NONE", "UNKNOWN", "SAME AS CONSIGNEE"):
        return True, "名称为空或匿名提单"
    for kw in LOGISTICS_AND_BANK_KEYWORDS:
        if kw in up:
            return True, f"国际货代/物流/银行抬头 ({kw.strip()})"
    return False, ""


def company_key(company_name: str) -> str:
    """公司名去掉大小写、空格和标点后的写法，用来认出同一家"""
    return re.sub(r"[\W_]+", "", (company_name or "").lower())


def table_contact_note(rec: Dict[str, str]) -> str:
    """名单里给了具体联系人时，写进线索摘要的一句话（同时用作标记）；不是具体联系人返回空串"""
    if rec.get("is_contact") != "1":
        return ""
    who = "，".join(x for x in (rec.get("contact_person"), rec.get("job_title")) if x)
    return f"{TABLE_CONTACT_MARK}：{rec['email']}" + (f"（{who}）" if who else "")


def is_table_contact(lead: Dict[str, Any]) -> bool:
    """这位客户现在用的邮箱，是不是用户名单里给的那位联系人"""
    em = (lead.get("email") or "").strip().lower()
    if not em:
        return False
    return re.search(re.escape(f"{TABLE_CONTACT_MARK}：{em}") + r"(?![\w.@\-])", lead.get("raw_snippet") or "") is not None


def _find_cols(headers: List[str], aliases: Tuple[str, ...], exclude: Tuple[str, ...] = ()) -> List[int]:
    """按叫法的优先级找列，含 exclude 里任何一个词的表头不算"""
    lows = [re.sub(r"\s+", " ", (h or "").strip().lower()) for h in headers]
    found: List[int] = []
    for a in aliases:
        for idx, low in enumerate(lows):
            if a in low and idx not in found and not any(w in low for w in exclude):
                found.append(idx)
    return found


def _header_score(row: List[str]) -> int:
    groups = (
        COMPANY_COL_ALIASES, COUNTRY_COL_ALIASES, PRODUCT_COL_ALIASES, WEBSITE_COL_ALIASES + LINK_COL_ALIASES,
        EMAIL_COL_ALIASES, CONTACT_COL_ALIASES, TITLE_COL_ALIASES,
    )
    # 表头都很短；带 @ 或网址的是数据行
    cells = [c for c in row if c and len(c) <= 60 and "@" not in c and "://" not in c]
    return sum(1 for g in groups if _find_cols(cells, g))


def _pick_website(row: List[str], site_cols: List[int], link_cols: List[int], email: str) -> str:
    """找这家公司的官网：跳过领英等平台链接，都没有时用企业邮箱的后缀"""
    mail_dom = email.split("@", 1)[1] if "@" in email else ""
    if mail_dom and (is_public_mail_domain(mail_dom) or is_blocked_platform(mail_dom)):
        mail_dom = ""
    for cols, sure in ((site_cols, True), (link_cols, False)):
        for i in cols:
            val = row[i].split()[0] if i < len(row) and row[i].split() else ""
            dom = extract_root_domain(val) if "@" not in val else ""
            if not re.fullmatch(r"[a-z0-9\-]+(\.[a-z0-9\-]+)+", dom) or is_blocked_platform(dom):
                continue
            if sure or not mail_dom or dom == mail_dom or dom.endswith("." + mail_dom) or mail_dom.endswith("." + dom):
                return val if val.lower().startswith(("http://", "https://")) else "https://" + val
    return "https://" + mail_dom if mail_dom else ""


def parse_customs_file(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    """
    解析上传的 .xlsx 或 .csv，海关提单和领英等渠道整理的客户名单都支持：
    1. 自动识别列名（公司、国家、商品、官网、邮箱、联系人、职位），领英链接不当官网
    2. 自动按公司名去重，同一家有多位联系人时留采购
    3. 自动剔除国际货代、船公司与匿名提单
    """
    ext = Path(filename).suffix.lower()
    rows_raw: List[List[str]] = []

    if ext in (".xlsx", ".xlsm"):
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
        ws = wb.active
        for r in ws.iter_rows(values_only=True):
            rows_raw.append(["" if cell is None else str(cell).strip() for cell in r])
        wb.close()
    else:
        text = None
        for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
            try:
                text = file_bytes.decode(enc)
                break
            except Exception:
                continue
        if text is None:
            raise ValueError("无法识别 CSV 文件编码，请另存为 UTF-8 CSV 或 .xlsx 格式")
        reader = csv.reader(io.StringIO(text))
        for r in reader:
            rows_raw.append([str(c).strip() for c in r])

    # 默认第一个非空行是表头；上面有大标题时，改用前 15 行里最像表头的那一行
    candidates = [i for i, r in enumerate(rows_raw[:15]) if any(r)]
    if not candidates:
        return {"total_rows": 0, "skipped_logistics": 0, "records": []}
    header_idx = candidates[0]
    best = max(candidates, key=lambda i: (_header_score(rows_raw[i]), -i))
    if _header_score(rows_raw[best]) >= max(2, _header_score(rows_raw[header_idx]) + 1):
        header_idx = best
    headers = rows_raw[header_idx]
    data_rows = rows_raw[header_idx + 1 :]

    comp_cols = _find_cols(headers, COMPANY_COL_ALIASES, _LINK_WORDS + _MAIL_PHONE_WORDS + _COMPANY_ATTR_WORDS + _TITLE_WORDS + _SELLER_WORDS)
    comp_col = comp_cols[0] if comp_cols else 0  # 若表头不标准，默认取第 1 列作为公司名
    country_cols = _find_cols(headers, COUNTRY_COL_ALIASES, _LINK_WORDS + _MAIL_PHONE_WORDS + _SELLER_WORDS)
    prod_cols = _find_cols(headers, PRODUCT_COL_ALIASES)
    title_cols = _find_cols(headers, TITLE_COL_ALIASES, _LINK_WORDS + _MAIL_PHONE_WORDS + ("company", "公司"))
    contact_cols = [
        i for i in _find_cols(headers, CONTACT_COL_ALIASES, _LINK_WORDS + _MAIL_PHONE_WORDS + _TITLE_WORDS + _CONTACT_ATTR_WORDS + ("company", "公司"))
        if i != comp_col
    ] or [i for i, h in enumerate(headers) if (h or "").strip().lower() in ("name", "person", "decision maker") and i != comp_col]
    first_name_cols = _find_cols(headers, ("first name", "firstname", "given name"))
    last_name_cols = _find_cols(headers, ("last name", "lastname", "surname", "family name"))
    not_site = ("linkedin", "领英", "facebook", "instagram", "twitter", "source", "来源")
    site_cols = _find_cols(headers, WEBSITE_COL_ALIASES, not_site)
    link_cols = [i for i in _find_cols(headers, LINK_COL_ALIASES, not_site) if i not in site_cols]
    # 「Email Status」这类列里没有邮箱，按实际内容多少排序
    email_cols = [
        (sum(1 for r in data_rows if i < len(r) and "@" in r[i]), -i) for i in _find_cols(headers, EMAIL_COL_ALIASES)
    ]
    email_cols = [-neg for cnt, neg in sorted(email_cols, reverse=True) if cnt]

    def cell(row: List[str], cols: List[int]) -> str:
        return next((re.sub(r"\s+", " ", row[i]).strip() for i in cols if i < len(row) and row[i].strip()), "")

    total_rows = 0
    skipped_logistics = 0
    by_company: Dict[str, Dict[str, str]] = {}

    for r in data_rows:
        if comp_col >= len(r):
            continue
        raw_name = re.sub(r"\s+", " ", r[comp_col]).strip()
        if not raw_name:
            continue
        total_rows += 1

        norm_key = company_key(raw_name)
        if not norm_key:
            continue

        base = {"company_name": raw_name, "country": next((c for i in country_cols if i < len(r) for c in [normalize_country(r[i])] if c), "")}
        is_bad, reason = is_logistics_or_bank(raw_name)
        if is_bad:
            if norm_key not in by_company:
                skipped_logistics += 1
                by_company[norm_key] = {
                    **base, "goods_desc": cell(r, prod_cols), "website": "", "email": "", "pre_filtered": "1", "filter_reason": reason,
                }
            continue

        emails = [e.lower() for i in email_cols if i < len(r) for e in extract_emails_from_html(r[i])]
        emails.sort(key=lambda e: is_public_mail_domain(e.split("@", 1)[1]))  # 有企业邮箱就不用个人的 Gmail
        website = _pick_website(r, site_cols, link_cols, emails[0] if emails else "")
        email = next((e for e in emails if not is_invalid_email_address(e)), "")
        contact = cell(r, contact_cols) or " ".join(x for x in (cell(r, first_name_cols), cell(r, last_name_cols)) if x)
        title = cell(r, title_cols)
        if "@" in contact or "://" in contact or len(contact.split()) > 6 or _COMPANY_SUFFIX_RE.search(contact) or company_key(contact) == norm_key:
            contact = ""
        role, priority = classify_email_role(email) if email else ("general", 0)
        is_contact = bool(email and (contact or title or priority >= 78))
        if is_contact and title:
            role = "colleague" if _OTHER_DEPT_TITLE_RE.search(title) and not _BUYER_TITLE_RE.search(title) else "buyer"
        elif is_contact and priority >= 78:
            role = "buyer"
        rec = {
            **base,
            "goods_desc": cell(r, prod_cols)[:300],
            "website": website,
            "domain": extract_root_domain(website) if website else "",
            "email": email,
            "email_role": role,
            "contact_person": contact,
            "job_title": title[:80],
            # 有姓名、职位，或邮箱本身就是个人邮箱，才算具体联系人；info@ 这类仍会去找更合适的采购邮箱
            "is_contact": "1" if is_contact else "0",
            "pre_filtered": "0",
            "filter_reason": "",
        }
        old = by_company.get(norm_key)
        rank = (bool(email), role == "buyer")
        if old is None or rank > (bool(old["email"]), old.get("email_role") == "buyer"):
            by_company[norm_key] = rec

    records = list(by_company.values())
    return {
        "total_rows": total_rows,
        "unique_count": len(records),
        "skipped_logistics": skipped_logistics,
        "contact_count": sum(1 for r in records if r.get("is_contact") == "1"),
        "records": records,
    }
