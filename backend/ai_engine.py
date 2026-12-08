import asyncio
import base64
import json
import re
import time
from typing import Any, Dict, List, Optional

import httpx

from .config import COUNTRY_PROFILES
from .database import add_log, get_setting
from .scraper import scrape_company_website

_rate_lock = asyncio.Lock()
_last_call_ts: float = 0.0
_quota_exhausted_models: Dict[str, str] = {}


def _extract_json(raw_text: str) -> Dict[str, Any]:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", txt)
        if m:
            return json.loads(m.group(0))
        raise ValueError(f"AI 返回结果非有效 JSON: {txt[:200]}")


async def call_gemini_parts_json(
    parts: List[Dict[str, Any]],
    temperature: float = 0.35,
    thinking_level: Optional[str] = None,
    skip_rate_limit: bool = False,
) -> Dict[str, Any]:
    """
    支持纯文本及多模态（PDF 产品图册 / 产品图片 inlineData）的 Gemini JSON 调用器，
    内置严格 13 秒防限速（人工实时交互可通过 skip_rate_limit 秒级直出）、thinkingLevel 成本控制与备用切换。
    """
    global _last_call_ts
    api_key = get_setting("gemini_api_key", "").strip()
    if not api_key:
        raise ValueError("尚未配置 Gemini API Key，请前往【系统设置】填写")

    primary = get_setting("primary_model", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback = get_setting("fallback_model", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    effective_thinking = (thinking_level or get_setting("thinking_level", "medium") or "medium").strip().lower()
    if effective_thinking not in {"low", "medium", "high", "xhigh"}:
        effective_thinking = "medium"

    try:
        min_interval = max(4.0, float(get_setting("ai_interval_seconds", "13") or "13"))
    except ValueError:
        min_interval = 13.0

    today = time.strftime("%Y-%m-%d")
    # 只用主模型；仅当主模型「今日免费额度用完」时才切到备用模型（已移除会 404 的旧模型）
    candidate_chain = []
    for m in [primary, fallback]:
        if m and m not in candidate_chain and _quota_exhausted_models.get(m) != today:
            candidate_chain.append(m)
    if not candidate_chain:
        raise RuntimeError(f"{primary} 与 {fallback} 今日免费额度均已用完，明天自动恢复")

    def _build_payload(model_name: str, allow_thinking: bool = True) -> Dict[str, Any]:
        gen_cfg: Dict[str, Any] = {
            "temperature": temperature,
            "responseMimeType": "application/json",
        }
        m_low = model_name.lower()
        if allow_thinking and ("gemini-4" in m_low or "gemini-3.8" in m_low or "gemini-3.5" in m_low):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": effective_thinking}
        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_cfg,
        }

    async def _run_chain() -> Dict[str, Any]:
        global _last_call_ts
        errors: List[str] = []
        for model_name in candidate_chain:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            switch_model = False
            use_thinking = True
            # 临时错误（每分钟限速 / 服务繁忙 / 网络超时）在同一个模型上退避重试 3 次，绝不因此换模型
            for attempt in range(3):
                if not skip_rate_limit:
                    elapsed = time.monotonic() - _last_call_ts
                    if elapsed < min_interval:
                        await asyncio.sleep(min_interval - elapsed)
                req_payload = _build_payload(model_name, allow_thinking=use_thinking)
                try:
                    async with httpx.AsyncClient(timeout=90.0) as client:
                        resp = await client.post(url, json=req_payload)
                    if not skip_rate_limit:
                        _last_call_ts = time.monotonic()
                except Exception as exc:
                    if not skip_rate_limit:
                        _last_call_ts = time.monotonic()
                    errors.append(f"{model_name} 网络超时/中断: {type(exc).__name__}")
                    await asyncio.sleep(2.0 if skip_rate_limit else 8.0 * (attempt + 1))
                    continue

                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates") or []
                    out_parts = (candidates[0].get("content", {}).get("parts", []) if candidates else [])
                    text_out = "".join(p.get("text", "") for p in out_parts)
                    if not text_out.strip():
                        errors.append(f"{model_name} 返回空内容")
                        continue
                    try:
                        return _extract_json(text_out)
                    except Exception as exc:
                        errors.append(f"{model_name} 返回格式异常: {exc}")
                        continue

                body = resp.text[:400]
                if resp.status_code == 400 and use_thinking and "thinking" in body.lower():
                    use_thinking = False
                    errors.append(f"{model_name} 不兼容 thinkingConfig，已自动回退默认思考参数")
                    continue

                if resp.status_code == 429:
                    if "PerDay" in body or "per day" in body.lower() or "daily" in body.lower():
                        _quota_exhausted_models[model_name] = today
                        errors.append(f"{model_name} 今日免费额度已用完")
                        if model_name == primary and len(candidate_chain) > 1:
                            add_log("AI引擎", f"{model_name} 今日免费额度已用完，今天剩余任务改用备用模型 {fallback}，明天自动切回", "warn")
                        switch_model = True
                        break
                    errors.append(f"{model_name} 每分钟限速 (429)，等待后重试")
                    await asyncio.sleep(5.0 if skip_rate_limit else 20.0 * (attempt + 1))
                    continue

                if resp.status_code in (500, 502, 503, 504):
                    errors.append(f"{model_name} 谷歌服务繁忙 ({resp.status_code})")
                    await asyncio.sleep(3.0 if skip_rate_limit else 10.0 * (attempt + 1))
                    continue

                if resp.status_code == 404:
                    errors.append(f"{model_name} 模型名不存在 (404)，请在系统设置检查模型名")
                    switch_model = True
                    break

                # 400/401/403 等：密钥或请求问题，重试无意义
                raise RuntimeError(f"{model_name} 调用失败 HTTP {resp.status_code}: {body[:200]}")

            if not switch_model:
                # 若主模型遇到谷歌服务器持续 503 繁忙/超时，允许本次临时切备用模型兜底（下条客户仍优先回主模型）
                if model_name == primary and len(candidate_chain) > 1 and any(("503" in e or "超时" in e) for e in errors):
                    add_log("AI引擎", f"{primary} 当前谷歌服务器拥堵繁忙，本次临时切换 {fallback} 接力处理不卡单", "warn")
                    continue
                break

        raise RuntimeError("；".join(errors[-3:]) or "Gemini 调用失败")

    if skip_rate_limit:
        return await _run_chain()
    async with _rate_lock:
        return await _run_chain()


async def call_gemini_json(
    prompt: str,
    temperature: float = 0.35,
    thinking_level: Optional[str] = None,
    skip_rate_limit: bool = False,
) -> Dict[str, Any]:
    return await call_gemini_parts_json(
        [{"text": prompt}],
        temperature=temperature,
        thinking_level=thinking_level,
        skip_rate_limit=skip_rate_limit,
    )


async def analyze_product_catalog_media(file_bytes: bytes, mime_type: str, filename: str) -> Dict[str, Any]:
    """
    利用 Gemini 4 Hydrogen 多模态视觉能力直接阅读用户上传的 PDF 产品图册或产品图片，
    自动提炼主营产品、规格材质卖点、英文品类词与适合开发的目标国家！
    """
    if len(file_bytes) > 19 * 1024 * 1024:
        raise ValueError("单个 PDF 图册或图片请控制在 19MB 以内（若画册过大可导出精选页上传）")

    b64_data = base64.b64encode(file_bytes).decode("ascii")
    prompt = f"""你是一位顶尖外贸产品总监。请仔细阅读这份我方上传的产品图册/图片文件（文件名：{filename}），包括里面的图片外观、款式系列、材质、尺寸容量、装箱数（PCS/CTN）等视觉与文字细节。

请帮我自动提炼出一份可直接用于外贸 B2B 搜客筛选与写开发信的产品知识档案，严格返回如下 JSON 格式：
{{
  "suggested_name": "简短清晰的中文产品线名称（如：塑料家居收纳 / 园艺塑料花盆 / 婚庆仿真花）",
  "category_en": "准确的英文核心品类词组（逗号分隔，3~6个词组，便于外贸搜索理解）",
  "selling_points": "分 1、2、3 条用精炼专业的中文总结从图册中看出的核心产品系列、材质工艺、装箱/定制优势（供AI写外语开发信时精准引用）",
  "target_buyer_profile": "一句话说明最适合采购这套图册产品的海外B端买家类型（如：连锁超市百货进口商、家居收纳批发商、园艺中心批发商等）",
  "recommended_countries": ["巴西", "墨西哥", "德国", "波兰", "美国"]
}}"""

    parts = [
        {"inlineData": {"mimeType": mime_type, "data": b64_data}},
        {"text": prompt},
    ]
    return await call_gemini_parts_json(parts, temperature=0.3, thinking_level="high")


async def analyze_own_website(website_url: str) -> Dict[str, Any]:
    """一键抓取我方自己的独立站官网（如 www.yingsunplastics.com），自动生成产品卖点档案"""
    info = await scrape_company_website(website_url)
    if not info.get("reachable"):
        raise ValueError(f"无法访问该网址: {info.get('error', '')}")

    prompt = f"""请阅读以下我方外贸独立站官网抓取内容（网址：{website_url}），帮我提炼出精准的产品档案供海外拓客与写开发信使用：

官网内容摘要：
{info.get('summary_text', '')[:7000]}

严格返回如下 JSON：
{{
  "suggested_name": "简短中文产品线名（如：塑料家居）",
  "brand_name": "从官网识别出的英文品牌或简短商号（不要冗长的省市拼音和 Trading 字眼，例如 Yingsun Plastics）",
  "category_en": "核心英文产品品类词（逗号分隔）",
  "selling_points": "分 1、2、3 条用精炼中文总结我方主营产品系列、材质与供应链优势",
  "contact_whatsapp": "{info.get('phone_whatsapp') or ''}"
}}"""
    return await call_gemini_json(prompt, temperature=0.3, thinking_level="medium")


async def generate_localized_search_queries(
    user_prompt: str,
    mode: str,
    product: Dict[str, Any],
    used_queries: Optional[List[str]] = None,
    refill_context: str = "",
) -> Dict[str, Any]:
    """根据用户输入的中文拓客需求（如：帮我找10家巴西的客户），生成地道母语搜索词并识别目标数量，自动避开历史已用关键词"""
    countries_hint = ", ".join(product.get("target_countries_list") or ["巴西", "墨西哥", "德国", "波兰", "美国"])
    mode_desc = (
        "Google Maps 线下实体批发商/进口商/连锁百货仓储搜索词（格式：当地母语行业批发词 + 主要商业城市名，不加 -负向词）"
        if mode == "google_maps"
        else "Google 全球网页搜索词（必须用目标国家的当地母语搜‘批发商/进口商/分销商’，如葡语 Atacadista/Importador、西语 Mayorista/Importadora、德语 Großhandel/Importeur、波兰语 Hurtownia、阿语 جملة مستورد，并在末尾加 -alibaba -amazon -temu -aliexpress -mercadolivre）"
    )

    history_block = ""
    if used_queries:
        sample_used = "\n".join(f"- {q}" for q in used_queries[:80])
        history_block = (
            f"\n【⚠️ 以下 {len(used_queries[:80])} 条搜索词之前已经用过，本次绝对不能重复！请换用全新的细分产品词（如收纳篮/垃圾桶/医药盒/保鲜盒/塑料盆/折叠箱）、"
            f"不同州或不同二三线商业城市名、或不同渠道词（distribuidora/atacado/importadora/bazar/utilidades/importer/wholesaler）挖新客户】：\n"
            f"{sample_used}\n"
        )

    refill_block = f"\n【🔥 接力补齐缺口任务说明】：{refill_context}\n" if refill_context else ""

    prompt = f"""你是一位精通全球小语种 B2B 搜索指令的外贸拓客专家。
【我方产品】：{product.get('name')} ({product.get('category_en')})
【产品卖点】：{product.get('selling_points')}
【默认市场参考】：{countries_hint}
【用户本次任务指令】：「{user_prompt}」
【当前搜索模式】：{mode_desc}{history_block}{refill_block}

要求：
1. 若用户在指令中明确提到了国家（例如“巴西”或“沙特阿拉伯”），则只针对用户指定的国家生成当地搜索词；特别是中东（沙特/阿联酋等）和欧洲大进口商往往官网为英文，补词时可按需混配几组『英文国家名 + 细分产品 + importer / distributor / wholesale』高精准英文词，扩大有效邮箱挖掘面！
2. 若用户在指令中提到了具体想找几家客户（例如“10家”、“80家”、“50个”），请在 target_lead_limit 中输出该数字；若未限制则输出 0。
3. 生成 6 到 8 条不同切入角度、不同细分品类或城市组合的高精准度搜索词，确保不与历史重复。
严格输出 JSON：
{{
  "target_lead_limit": 0,
  "queries": [
    {{
      "country": "国家中文名（如 巴西 / 德国 / 波兰 / 墨西哥 / 美国）",
      "gl": "两位小写国别码（如 br / de / pl / mx / us / cl / es）",
      "hl": "两位小写语言码（如 pt / de / pl / es / en）",
      "language": "当地母语名称（如 葡萄牙语 / 德语 / 波兰语 / 西班牙语 / 英语）",
      "query": "具体的搜索关键词字符串"
    }}
  ]
}}"""
    res = await call_gemini_json(prompt, temperature=0.3, thinking_level="medium")
    queries = res.get("queries") or []
    valid = []
    for q in queries[:8]:
        if q.get("query"):
            country_cn = q.get("country") or "美国"
            prof = COUNTRY_PROFILES.get(country_cn, {})
            valid.append(
                {
                    "country": country_cn,
                    "gl": (q.get("gl") or prof.get("gl") or "us").lower(),
                    "hl": (q.get("hl") or prof.get("hl") or "en").lower(),
                    "language": q.get("language") or prof.get("lang") or "英语",
                    "query": q["query"].strip(),
                }
            )
    return {
        "target_lead_limit": int(res.get("target_lead_limit") or 0),
        "queries": valid,
    }


async def evaluate_and_write_outreach(lead: Dict[str, Any], product: Dict[str, Any]) -> Dict[str, Any]:
    email = lead.get("email") or ""
    email_role = lead.get("email_role") or "general"
    contact_person = lead.get("contact_person") or ""
    brand_name = product.get("brand_name") or product.get("name") or ""
    sig_template = product.get("sender_signature") or f"{{SENDER_NAME}} | {{SENDER_TITLE}}\n{brand_name}"

    role_instruction = {
        "buyer": (
            "当前邮箱属于【采购部 / 进口部 / 决策人邮箱】（direct_pitch 模式）："
            "用第一人称「我」的真实业务员口语写 70~95 词极简短邮件（禁止写“我们团队怀着浓厚兴趣…”或堆砌生硬括号缩写）："
            "第1句自然打招呼并直接亮明身份与主营：我是来自【中国源头工厂】（例如 Fábrica direta na China / Direct factory in China）的 {SENDER_NAME}，我们厂专门做【写出2~3个最贴合对方的具体主打产品，如塑料收纳箱、食品级密封保鲜盒、塑料垃圾桶】；"
            "第2句自然提起对方经销的相关家居产品，用大白话聊出中国工厂直供的实在好处（如模具可以套叠装柜，从中国发整柜海运能省不少运费，也能按你们市场需求定制贴牌）；"
            "第3句低门槛收尾：询问方不方便发一份最新 PDF 图册和工厂 FOB 报价单给对方对比看看。"
        ),
        "colleague": (
            "当前邮箱属于【销售部或其他部门同事邮箱】（referral_ask 内部求引荐模式）："
            "不要发推销长文！用第一人称「我」像普通同事聊天一样写 3 句短话（50~70 词）的『真人求转交邮件』："
            "第1句礼貌打招呼并一句话说清自己是谁、从哪来、做什么：我是【中国源头工厂】（如 Fábrica na China / China factory）的 {SENDER_NAME}，我们厂主要生产【写出2~3个具体产品名，如塑料收纳箱、密封保鲜盒和垃圾桶】；"
            "第2句自然提起看到贵司网站上也有在卖这类日用百货，本来想把最新厂价目录发给采购看下，但在网站没找到负责这块的直联邮箱；"
            "第3句客气请托：能不能顺手告诉我贵司负责这类采购（Purchasing / Compras / Einkauf）的同事邮箱，或者帮忙内部转一下？非常感谢！"
        ),
        "general": (
            "当前邮箱属于【公司公用总机邮箱 info@/contato@】（general_route 模式）："
            "用第一人称「我」的真实业务员口语写 60~80 词清晰短邮件："
            "开头自然打招呼并直接亮明【中国源头工厂 + 2~3个具体主打产品（如塑料收纳箱、食品级密封保鲜盒、塑料垃圾桶）】，"
            "用一句口语点明看到贵司在做同类家居百货、我们从中国直供走整柜套叠装箱能帮买方省不少成本和运费，最后客气请收件人帮忙转给采购同事看是否方便发份图册和厂价单。"
        ),
    }.get(email_role, "")

    prompt = f"""你是一位拥有 15 年经验的实战派外贸 B2B 客户背调与多语种写信专家（极其反感生硬 AI 群发味，写的每一封信都像真人业务员随手写的工作邮件）。
【我方当前独立业务线】：{product.get('name')} | 对外英文商号：{brand_name}（所在地：**中国源头出口工厂 / China Direct Factory**）
【核心英文品类】：{product.get('category_en')}
【核心卖点】：
{product.get('selling_points')}
【邮件末尾落款模板（请原样保留其中的 {{SENDER_NAME}} 和 {{SENDER_TITLE}} 占位符，以便发信时自动填入实际发件邮箱对应的业务员姓名！）】：
{sig_template}

【待评估海外目标公司信息】：
- 公司名称：{lead.get('company_name')}
- 网站域名：{lead.get('domain')}
- 国家参考：{lead.get('country') or '请根据网站内容和域名后缀识别'}
- 线索来源：{lead.get('source')} | 摘要：{lead.get('raw_snippet')}
- 官网负责人姓名：{contact_person or '未知'}
- 目标联系邮箱：{email} （初步角色：{email_role}）
- 官网抓取正文摘要：
{lead.get('site_summary') or '（请结合公司名与摘要判断）'}

【严格分级标准（公司对口度 + 邮箱含金量双重考核！）】：
- "A" 级（80~100分，双满分王炸）：必须同时满足 ① 公司确实是海外本土进口商/批发商/分销商/大型连锁买家；且 ② 当前目标联系邮箱（{email}，初步角色：{email_role}）确实属于『一手采购部 / 进口部 / 供应商管理 / 老板高管个人直属邮箱』（如 compras@, purchasing@, import@, einkauf@, fornecedores@, diretor@ 等）！
- "B" 级（55~79分，对口潜力池 / 求引荐池）：① 公司业务非常对口，但当前只拿到了销售部（vendas@/sales@）、售后客服（sac@/atendimento@）或前台总机（info@/contato@）邮箱，尚未拿到一手采购邮箱（最高封顶只能给 B 级，绝不能给 A 级！）；或者 ② 公司属于本土自有工厂品牌/区域零售连锁，有贴牌补充潜力。
- "C" 级（0~54分，淘汰不发信）：中国出口同行/工厂、国际物流货代、电商平台、完全不相关行业、纯个人博客小微店。

【写信铁律（仅当评为 A 或 B 级时生成邮件，C 级留空字符串）】：
1. 语言选择：必须根据该客户所在国家使用地道口语化的当地商务母语（如巴西必须用自然亲切的巴西葡萄牙语 Português do Brasil，墨西哥/智利/西班牙用西班牙语，德国用德语，波兰用波兰语，美英用英语等）。
2. 【标题必须一眼看懂】：标题严禁写成空洞的“简短联系/Breve contato”！必须在标题里自然点出**“中国工厂/直接供应 + 核心具体产品”**（例如巴西葡语：`Fábrica na China — Caixas organizadoras e potes (A/C Compras)` 或 `Catálogo de fábrica (China) — Utilidades Plásticas`），让收件人没点开前就知道我们是中国做什么的厂家。
3. 【极强真人感 + 必亮明中国工厂与主营】：
   - 正文前两句必须让客户一秒看懂两件事：① **我们是中国直供工厂**（绝不能含糊写成泛泛的“制造商”让老外以为你在当地）；② **我们具体生产什么产品**（比如塑料收纳箱、食品级密封保鲜盒、塑料垃圾桶等具体品名）。
   - **全面禁止 AI 群发腔黑话**：禁止出现「怀着浓厚兴趣浏览了贵司 (vimos com interesse / visited with great interest)」「我们是领先供应商 (leading manufacturer)」「括号堆叠卖点 (OEM/FOB/PP/PET)」「公文官腔长难句」。改用真人业务员「我 (`I` / `Eu`)」的随和实在聊天口吻，短句为主。
   - 第1封纯文本防进垃圾箱，正文不要带 http:// 网址链接；末尾落款请使用上方提供的落款模板，保留 `{{SENDER_NAME}}` 和 `{{SENDER_TITLE}}` 占位符不要擅自替换成别人名字！
4. 策略指令：{role_instruction}
5. 【第1封严禁群发感】：第1封开发信（body_foreign 和 body_cn）只到落款结束为止，**绝对不要附带**“如不希望再收到此类邮件/退订/不再打扰”之类生硬客套免责声明，保持像真人业务员 1 对 1 手写发送的自然商务语气！
6. 同步生成 5 天未回时的第 2 封同线程简短当地母语跟进信（35~55词，同样使用第一人称随和提醒“嗨，顺便问一下上次我发的中国工厂目录你们看到没”，并保留 `{{SENDER_NAME}}` 占位符）；**仅在这第 2 封的落款后**，用当地自然口语附上一句温和体贴的人话版收尾（例如意为“如果暂时不考虑从中国补货也没关系，回我一声我就不多打扰啦”），切忌使用冰冷的群发退订模板语。

请严格返回以下 JSON：
{{
  "country": "识别出的客户所在国家中文名（如 巴西 / 德国 / 波兰 / 墨西哥 / 美国）",
  "language": "使用的当地母语名称（如 葡萄牙语 / 德语 / 波兰语 / 西班牙语 / 英语）",
  "grade": "A 或 B 或 C",
  "score": 88,
  "grade_reason": "用一两句通俗中文说明这家公司主营什么、为什么评为该等级",
  "outreach_angle": "direct_pitch 或 referral_ask 或 general_route",
  "subject": "当地母语邮件标题",
  "body_foreign": "发给客户的完整当地母语第1封邮件正文（末尾含 {{SENDER_NAME}} 占位符落款，不含退订/免打扰声明）",
  "subject_cn": "邮件标题的中文翻译",
  "body_cn": "第1封邮件正文的中文对照翻译（不含退订/免打扰声明）",
  "followup_body_foreign": "5天未回时的第2封简短母语跟进正文（落款后附温和自然人话版不打扰收尾）",
  "followup_body_cn": "第2封跟进正文的中文翻译（含末尾温和人话版不打扰收尾）"
}}"""

    target_thinking = "high" if email_role == "buyer" else "medium"
    return await call_gemini_json(prompt, temperature=0.4, thinking_level=target_thinking)


async def analyze_incoming_reply(
    lead: Dict[str, Any], product: Dict[str, Any], reply_subject: str, reply_text: str, sender_person_name: str = "Jay"
) -> Dict[str, Any]:
    prompt = f"""你是一位资深外贸跟单专家。请分析海外客户回信意图、翻译成中文，并用我方对应业务员身份（{sender_person_name} | {product.get('brand_name') or product.get('name')}）预拟地道母语回复草稿。
【我方产品】：{product.get('name')} | 卖点：{product.get('selling_points')}
【客户公司】：{lead.get('company_name')} ({lead.get('country')} · 语言：{lead.get('language')})
【客户最新回信标题】：{reply_subject}
【客户最新回信原文】：
{reply_text[:3000]}

意图分类（4选1）：
- "interested"：索要目录/报价单、询问 MOQ/产品细节或表达合作意向
- "referral"：对方同事告知了负责采购的同事姓名或新邮箱
- "ooo"：自动休假回复
- "unsubscribe"：明确拒绝或要求退订

严格输出 JSON：
{{
  "intent": "interested 或 referral 或 ooo 或 unsubscribe",
  "summary_tag": "6~10字中文摘要",
  "body_cn": "客户回信全文准确中文翻译",
  "extracted_referral_email": "若提供了新采购邮箱则提取，否则空字符串",
  "draft_reply_foreign": "若为 interested 或 referral，用客户当地商务母语预拟简短自然的回复草稿（落款必须严格签：{sender_person_name} | {product.get('brand_name') or product.get('name')}，严禁签成其他名字）",
  "draft_reply_cn": "上述回复草稿的完整准确中文对照翻译（供我方业务员直接核对意思）"
}}"""
    return await call_gemini_json(prompt, temperature=0.3, thinking_level="high")


async def translate_chinese_to_customer_lang(
    chinese_draft: str,
    lead: Dict[str, Any],
    product: Dict[str, Any],
    sender_person_name: str = "Jay",
    live_mode: bool = False,
) -> Dict[str, str]:
    brand = product.get("brand_name") or product.get("name") or ""
    prompt = f"""你是一位母语级外贸谈判翻译专家。
客户公司：{lead.get('company_name')} ({lead.get('country')})
目标语言：{lead.get('language') or '英语'}
我方业务员真实署名：{sender_person_name} | {brand}

请将以下中文回复大意转化为地道自然的【{lead.get('language') or '英语'}】商务邮件正文（带合适称呼与落款，落款必须使用真实业务员名字 {sender_person_name}，切勿写成其他人名）：
「{chinese_draft}」

严格输出 JSON：
{{
  "foreign_text": "转化后的完整外语邮件正文",
  "back_translation_cn": "中文核对译文"
}}"""
    t_lv = "low" if live_mode else "medium"
    return await call_gemini_json(prompt, temperature=0.35, thinking_level=t_lv, skip_rate_limit=True)


async def translate_foreign_to_chinese(foreign_text: str, lead: Dict[str, Any]) -> Dict[str, str]:
    prompt = f"""你是一位资深外贸翻译专家。请将下面这段准备发给海外客户（{lead.get('company_name')} · {lead.get('country')}）的外语商务邮件全文，准确自然地翻译成简体中文供外贸业务员审阅核对：

「{foreign_text}」

严格输出 JSON：
{{
  "chinese_text": "完整准确、通顺易懂的简体中文翻译"
}}"""
    return await call_gemini_json(prompt, temperature=0.2, thinking_level="low", skip_rate_limit=True)
