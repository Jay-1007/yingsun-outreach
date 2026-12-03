import csv
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import openpyxl

from .scraper import extract_root_domain

# 海关提单原表中常见的国际货代 / 船公司 / 银行抬头（直接本地秒踢，不浪费搜索和 AI 额度）
LOGISTICS_AND_BANK_KEYWORDS = (
    "EXPEDITORS", "KUEHNE", "NAGEL", "SCHENKER", "DHL ", "FEDEX", "UPS SUPPLY",
    "DSV ", "MAERSK", "CMA CGM", "HAPAG", "COSCO", "MSC MEDITERRANEAN",
    "LOGISTICS", "LOGISTICA", "FREIGHT", "FORWARDING", "FORWARDER", "SPEDITION",
    "CUSTOMS BROKER", "CARGO", "SHIPPING LINE", "TRANSPORTES", "TO THE ORDER",
    "BANK OF ", "HSBC ", "CITIBANK", "WELLS FARGO", "CHASE BANK",
)

COMPANY_COL_ALIASES = (
    "importer", "consignee", "buyer", "customer", "company", "purchaser", "notify",
    "采购商", "进口商", "收货人", "买家", "客户名称", "公司名称", "企业名称", "国外买家",
)
COUNTRY_COL_ALIASES = (
    "country", "dest", "destination", "market", "nation",
    "国家", "目的国", "采购国", "进口国", "地区",
)
PRODUCT_COL_ALIASES = (
    "product", "goods", "description", "commodity", "hs_desc", "item",
    "商品", "产品", "货物描述", "品名", "海关编码描述",
)
WEBSITE_COL_ALIASES = ("website", "url", "domain", "web", "网址", "官网", "网站")
EMAIL_COL_ALIASES = ("email", "e-mail", "mail", "邮箱", "电子邮件")


def is_logistics_or_bank(company_name: str) -> Tuple[bool, str]:
    up = (company_name or "").upper().strip()
    if len(up) < 3 or up in ("N/A", "NONE", "UNKNOWN", "SAME AS CONSIGNEE"):
        return True, "名称为空或匿名提单"
    for kw in LOGISTICS_AND_BANK_KEYWORDS:
        if kw in up:
            return True, f"国际货代/物流/银行抬头 ({kw.strip()})"
    return False, ""


def _match_col_index(headers: List[str], aliases: Tuple[str, ...]) -> int:
    for idx, h in enumerate(headers):
        low = (h or "").strip().lower()
        for a in aliases:
            if a in low:
                return idx
    return -1


def parse_customs_file(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    """
    解析上传的 .xlsx 或 .csv 海关老数据文件：
    1. 自动识别列名（买家公司名、国家、采购商品描述、可能自带的官网/邮箱）
    2. 自动按公司名去重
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

    # 找到第一个非空表头行
    header_idx = -1
    headers: List[str] = []
    for i, r in enumerate(rows_raw[:15]):
        non_empty = [c for c in r if c]
        if len(non_empty) >= 1:
            header_idx = i
            headers = r
            break

    if header_idx < 0:
        return {"total_rows": 0, "skipped_logistics": 0, "records": []}

    comp_col = _match_col_index(headers, COMPANY_COL_ALIASES)
    if comp_col < 0:
        # 若表头不标准，默认取第 1 列作为公司名
        comp_col = 0
    country_col = _match_col_index(headers, COUNTRY_COL_ALIASES)
    prod_col = _match_col_index(headers, PRODUCT_COL_ALIASES)
    web_col = _match_col_index(headers, WEBSITE_COL_ALIASES)
    email_col = _match_col_index(headers, EMAIL_COL_ALIASES)

    data_rows = rows_raw[header_idx + 1 :]
    total_rows = 0
    skipped_logistics = 0
    seen_names = set()
    records: List[Dict[str, str]] = []

    for r in data_rows:
        if comp_col >= len(r):
            continue
        raw_name = re.sub(r"\s+", " ", r[comp_col]).strip()
        if not raw_name:
            continue
        total_rows += 1

        norm_key = re.sub(r"[^a-z0-9\u4e00-\u9fa5]", "", raw_name.lower())
        if not norm_key or norm_key in seen_names:
            continue
        seen_names.add(norm_key)

        is_bad, reason = is_logistics_or_bank(raw_name)
        if is_bad:
            skipped_logistics += 1
            records.append(
                {
                    "company_name": raw_name,
                    "country": r[country_col] if (0 <= country_col < len(r)) else "",
                    "goods_desc": r[prod_col] if (0 <= prod_col < len(r)) else "",
                    "website": "",
                    "email": "",
                    "pre_filtered": "1",
                    "filter_reason": reason,
                }
            )
            continue

        website = r[web_col] if (0 <= web_col < len(r)) else ""
        email = r[email_col] if (0 <= email_col < len(r)) else ""
        if not website and "@" in email:
            website = "https://" + email.split("@", 1)[1].strip()

        records.append(
            {
                "company_name": raw_name,
                "country": r[country_col] if (0 <= country_col < len(r)) else "",
                "goods_desc": (r[prod_col] if (0 <= prod_col < len(r)) else "")[:300],
                "website": website,
                "domain": extract_root_domain(website) if website else "",
                "email": email.lower().strip(),
                "pre_filtered": "0",
                "filter_reason": "",
            }
        )

    return {
        "total_rows": total_rows,
        "unique_count": len(records),
        "skipped_logistics": skipped_logistics,
        "records": records,
    }
