import asyncio
import base64
import json
import random
import re
import time
from typing import Any, Dict, List, Optional

import httpx

from .config import COUNTRY_PROFILES, get_data_dir
from .customs import is_table_contact
from .database import add_log, get_setting, update_settings
from .net_helper import format_net_exception, smart_http_request
from .scraper import scrape_company_website

_rate_locks: Dict[str, asyncio.Lock] = {}
_last_call_ts_map: Dict[str, float] = {}
_quota_exhausted_models_map: Dict[str, Dict[str, str]] = {}
_fatal_billing_block_until_map: Dict[str, float] = {}
_fatal_billing_reason_map: Dict[str, str] = {}


def _ws_key() -> str:
    return str(get_data_dir())


def _get_rate_lock(ws_k: str) -> asyncio.Lock:
    lk = _rate_locks.get(ws_k)
    if lk is None:
        lk = asyncio.Lock()
        _rate_locks[ws_k] = lk
    return lk


def reset_billing_circuit_breaker() -> None:
    """用户充值或重新保存密钥/重启自动运行后，立即解除当前工作空间的 402/401/403 账单熔断状态"""
    ws_k = _ws_key()
    _fatal_billing_block_until_map[ws_k] = 0.0
    _fatal_billing_reason_map[ws_k] = ""

EXTRA_COUNTRY_PROFILES: Dict[str, Dict[str, Any]] = {
    "土耳其": {"gl": "tr", "hl": "tr", "lang": "土耳其语 (Türkçe)", "tz_offset": 3, "domain_hint": ".tr"},
    "韩国": {"gl": "kr", "hl": "ko", "lang": "韩语 (한국어)", "tz_offset": 9, "domain_hint": ".kr"},
    "越南": {"gl": "vn", "hl": "vi", "lang": "越南语 (Tiếng Việt)", "tz_offset": 7, "domain_hint": ".vn"},
    "泰国": {"gl": "th", "hl": "th", "lang": "泰语 (ไทย)", "tz_offset": 7, "domain_hint": ".th"},
    "印尼": {"gl": "id", "hl": "id", "lang": "印尼语 (Bahasa Indonesia)", "tz_offset": 7, "domain_hint": ".id"},
    "马来西亚": {"gl": "my", "hl": "ms", "lang": "马来语/英语", "tz_offset": 8, "domain_hint": ".my"},
    "卡塔尔": {"gl": "qa", "hl": "ar", "lang": "阿拉伯语 (العربية)", "tz_offset": 3, "domain_hint": ".qa"},
    "科威特": {"gl": "kw", "hl": "ar", "lang": "阿拉伯语 (العربية)", "tz_offset": 3, "domain_hint": ".kw"},
    "阿曼": {"gl": "om", "hl": "ar", "lang": "阿拉伯语 (العربية)", "tz_offset": 4, "domain_hint": ".om"},
    "埃及": {"gl": "eg", "hl": "ar", "lang": "阿拉伯语 (العربية)", "tz_offset": 2, "domain_hint": ".eg"},
}

COUNTRY_ALIASES: Dict[str, str] = {
    "沙特阿拉伯": "沙特阿拉伯",
    "沙特": "沙特阿拉伯",
    "阿联酋": "阿联酋",
    "迪拜": "阿联酋",
    "巴西": "巴西",
    "墨西哥": "墨西哥",
    "德国": "德国",
    "波兰": "波兰",
    "西班牙": "西班牙",
    "法国": "法国",
    "意大利": "意大利",
    "荷兰": "荷兰",
    "智利": "智利",
    "哥伦比亚": "哥伦比亚",
    "阿根廷": "阿根廷",
    "秘鲁": "秘鲁",
    "俄罗斯": "俄罗斯",
    "日本": "日本",
    "美国": "美国",
    "英国": "英国",
    "澳大利亚": "澳大利亚",
    "澳洲": "澳大利亚",
    "加拿大": "加拿大",
    "土耳其": "土耳其",
    "韩国": "韩国",
    "越南": "越南",
    "泰国": "泰国",
    "印度尼西亚": "印尼",
    "印尼": "印尼",
    "马来西亚": "马来西亚",
    "卡塔尔": "卡塔尔",
    "科威特": "科威特",
    "阿曼": "阿曼",
    "埃及": "埃及",
}


def get_country_profile(country_cn: str) -> Dict[str, Any]:
    c = (country_cn or "").strip()
    if c in COUNTRY_PROFILES:
        return COUNTRY_PROFILES[c]
    if c in EXTRA_COUNTRY_PROFILES:
        return EXTRA_COUNTRY_PROFILES[c]
    canon = COUNTRY_ALIASES.get(c, "")
    if canon:
        return COUNTRY_PROFILES.get(canon) or EXTRA_COUNTRY_PROFILES.get(canon) or {}
    return {}


def extract_pinned_country_from_prompt(user_prompt: str) -> Optional[Dict[str, Any]]:
    """
    若用户在指令中明确指定了唯一目标国家（如「沙特阿拉伯」「巴西」「德国」），返回锁定的国家与当地官方母语配置。
    """
    text = (user_prompt or "").strip()
    if not text:
        return None
    matched: List[str] = []
    # 按别名长度从长到短匹配，避免子串重复
    for alias in sorted(COUNTRY_ALIASES.keys(), key=len, reverse=True):
        if alias in text:
            canon = COUNTRY_ALIASES[alias]
            if canon not in matched:
                matched.append(canon)
    if len(matched) != 1:
        return None

    canon_country = matched[0]
    prof = get_country_profile(canon_country)
    if not prof:
        return None
    force_en = bool(re.search(r"(用英语|用英文|写英语|写英文|英语开发信|英文开发信|英语版本|english\s+email)", text, re.IGNORECASE))
    target_lang = "英语 (English)" if force_en else (prof.get("lang") or "英语 (English)")
    return {
        "country": canon_country,
        "gl": prof.get("gl", "us"),
        "hl": "en" if force_en else prof.get("hl", "en"),
        "lang": target_lang,
        "domain_hint": prof.get("domain_hint", ""),
        "force_english": force_en,
    }


def is_country_matching_target(ai_country: str, expected_country: str) -> bool:
    """校验 AI 识别出的真实国家是否与任务锁定的目标国家一致（拦截美国/印度/中国/阿联酋等跨国跑偏）"""
    exp = (expected_country or "").strip()
    if not exp:
        return True
    got = (ai_country or "").strip()
    if not got:
        return True

    exp_canon = COUNTRY_ALIASES.get(exp, exp)
    # 明确包含其他国家且开头不是目标国（例如“阿联酋（业务覆盖沙特等中东地区）”）必须判定为不匹配！
    primary_part = re.split(r"[（(\[/、,，]", got)[0].strip()
    primary_canon = COUNTRY_ALIASES.get(primary_part, primary_part)
    if primary_canon == exp_canon or exp_canon in primary_part or primary_part in exp_canon:
        return True
    return False


def _looks_like_english_business_text(text: str) -> bool:
    """判断邮件正文是否为自然规范的英语商务文本（且不含大量中文字符）"""
    txt = (text or "").strip()
    if not txt:
        return False
    if len(re.findall(r"[\u4e00-\u9fff]", txt)) >= 6:
        return False
    en_hits = len(
        re.findall(
            r"\b(?:hello|hi|dear|from|china|factory|plastic|storage|boxes|containers|bins|catalog|purchasing|buyer|team|please|thanks|regards|supply|wholesale|direct)\b",
            txt,
            re.IGNORECASE,
        )
    )
    ascii_letters = len(re.findall(r"[A-Za-z]", txt))
    return en_hits >= 3 and ascii_letters >= 40


def verify_outreach_language_match(
    expected_lang: str,
    body_text: str,
    reported_lang: str = "",
    allow_english: bool = True,
) -> bool:
    """
    校验生成的开发信正文语言是否合法合理：
    1. 严禁出现中文正文或挂羊头卖狗肉（声称写了阿语/俄语/日韩语却不含对应文字）；
    2. 当 allow_english=True（全球背调自适应模式）：允许在「目标国当地母语」与「国际商务英语」之间按客户官网实际语言智能切换！
    """
    exp = (expected_lang or "").strip()
    body = (body_text or "").strip()
    if not body:
        return True
    # 无论何国客户，发给海外买家的外语正文严禁误写成大段中文
    if len(re.findall(r"[\u4e00-\u9fff]", body)) >= 12:
        return False

    rep_low = (reported_lang or "").strip().lower()
    is_rep_english = any(k in rep_low for k in ("英语", "english"))
    if allow_english and is_rep_english and _looks_like_english_business_text(body):
        return True

    check_lang = (reported_lang or "").strip() or exp
    if not check_lang:
        return True
    if "英语" in check_lang or "english" in check_lang.lower():
        return _looks_like_english_business_text(body)

    if "阿拉伯语" in check_lang or "العربية" in check_lang:
        return len(re.findall(r"[\u0600-\u06FF]", body)) >= 8
    if "俄语" in check_lang:
        return len(re.findall(r"[\u0400-\u04FF]", body)) >= 8
    if "日语" in check_lang:
        return len(re.findall(r"[\u3040-\u30FF]", body)) >= 5
    if "韩语" in check_lang:
        return len(re.findall(r"[\uAC00-\uD7AF]", body)) >= 5
    if "泰语" in check_lang:
        return len(re.findall(r"[\u0E00-\u0E7F]", body)) >= 8

    if not allow_english:
        if rep_low in ("英语", "english", "美式英语", "英式英语"):
            return False
        if re.search(r"(?m)^(?:Hi|Hello|Dear)\s+\w+,", body) and re.search(
            r"\b(?:I'm\s+\w+\s+from|direct factory in China|purchasing team|could you share|our factory catalog)\b",
            body,
            re.IGNORECASE,
        ):
            return False
    return True


def detect_site_language_hint(site_summary: str, raw_snippet: str, expected_lang: str) -> str:
    """基于抓取的官网正文与摘要，本地 0 成本预判该客户官网当前实际主语言，辅助 AI 精准选语种"""
    sample = f"{site_summary or ''}\n{raw_snippet or ''}"[:2500]
    if not sample.strip():
        return f"官网摘要较少，请结合公司名、邮箱人名与所在国习惯在【{expected_lang or '当地母语'}】与【英语】中择优选择。"

    ar_cnt = len(re.findall(r"[\u0600-\u06FF]", sample))
    ru_cnt = len(re.findall(r"[\u0400-\u04FF]", sample))
    jp_cnt = len(re.findall(r"[\u3040-\u30FF]", sample))
    kr_cnt = len(re.findall(r"[\uAC00-\uD7AF]", sample))
    th_cnt = len(re.findall(r"[\u0E00-\u0E7F]", sample))
    en_words = len(
        re.findall(
            r"\b(?:about|contact|products?|wholesale|home|storage|plastic|company|services?|quality|trading|solutions?|kitchen|containers?|boxes|bins|catalog|supplier|distributor|importer|the|and|for|with|our|your)\b",
            sample,
            re.IGNORECASE,
        )
    )
    non_ascii_latin = len(
        re.findall(r"[ãõçáéíóúâêôàüößäñłśźżćńęąğışÃÕÇÁÉÍÓÚÂÊÔÀÜÖÄÑŁŚŹŻĆŃĘĄĞİŞ]", sample)
    )

    if ar_cnt >= 16:
        return "官网抓取内容以阿拉伯语为主（如若采购联系人明显是外籍英文名可改用英语，否则优先使用地道阿拉伯语）。"
    if ru_cnt >= 16:
        return "官网抓取内容以俄语为主，优先使用俄语。"
    if jp_cnt >= 12:
        return "官网抓取内容以日语为主，优先使用日语。"
    if kr_cnt >= 12:
        return "官网抓取内容以韩语为主，优先使用韩语。"
    if th_cnt >= 16:
        return "官网抓取内容以泰语为主，优先使用泰语。"
    if non_ascii_latin >= 3 and en_words <= 3:
        return f"官网抓取内容明显为当地母语（{expected_lang or '本土语种'}），优先使用地道【{expected_lang or '当地母语'}】撰写。"
    if en_words >= 6 and ar_cnt < 6 and non_ascii_latin <= 3:
        return f"官网抓取内容主要为纯英文国际商务站（即使位于非英语国家，大概率由外籍经理或国际采购部用英语办公），建议优先使用地道简洁的【英语】撰写！"
    return f"请根据官网正文与联系人姓氏判断：官网和联系人偏本土传统批发商则用【{expected_lang or '当地母语'}】，若官网为英文或联系人明显为外籍/国际采购部则用【英语】。"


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
    ws_k = _ws_key()
    if time.monotonic() < _fatal_billing_block_until_map.get(ws_k, 0.0):
        raise RuntimeError(
            _fatal_billing_reason_map.get(ws_k)
            or "Gemini API 处于账单/密钥熔断保护期，请检查 Google AI Studio 账单或密钥后保存设置恢复"
        )

    api_key = get_setting("gemini_api_key", "").strip()
    if not api_key:
        raise ValueError("尚未配置 Gemini API Key，请前往【系统设置】填写")

    primary = get_setting("primary_model", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback = get_setting("fallback_model", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    effective_thinking = (thinking_level or get_setting("thinking_level", "medium") or "medium").strip().lower()
    if effective_thinking not in {"minimal", "low", "medium", "high", "xhigh"}:
        effective_thinking = "medium"

    try:
        min_interval = max(1.0, float(get_setting("ai_interval_seconds", "13") or "13"))
    except ValueError:
        min_interval = 13.0

    today = time.strftime("%Y-%m-%d")
    ws_quota = _quota_exhausted_models_map.setdefault(ws_k, {})
    # 严格锁定用户指定的主用模型：遇谷歌 503 繁忙 / 限速 / 网络超时时耐心等待后原地重试，绝不降级切换 3.8-flash！
    if ws_quota.get(primary) == today:
        raise RuntimeError(f"{primary} 今日免费额度已用完，已按设定锁定不切换备用模型，明天自动恢复")
    candidate_chain = [primary]

    def _build_payload(model_name: str, allow_thinking: bool = True, level_override: Optional[str] = None) -> Dict[str, Any]:
        gen_cfg: Dict[str, Any] = {
            "temperature": temperature,
            "responseMimeType": "application/json",
        }
        m_low = model_name.lower()
        lvl = (level_override or effective_thinking).strip().lower()
        # 仅 Helium 系列支持极省钱的 minimal 极简思考档位；其余模型自动安全回退为 low，防 400 报错
        if lvl == "minimal" and "helium" not in m_low:
            lvl = "low"
        if allow_thinking and ("gemini-4" in m_low or "helium" in m_low or "gemini-3.8" in m_low or "gemini-3.5" in m_low):
            gen_cfg["thinkingConfig"] = {"thinkingLevel": lvl}
        return {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_cfg,
        }

    async def _run_chain() -> Dict[str, Any]:
        errors: List[str] = []
        max_attempts = 3 if skip_rate_limit else 5
        busy_waits = (3.0, 5.0, 8.0) if skip_rate_limit else (10.0, 20.0, 35.0, 45.0, 60.0)

        for model_name in candidate_chain:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            use_thinking = True
            cur_level: Optional[str] = None
            # 临时错误（谷歌服务繁忙 503 / 每分钟限速 429 / 网络瞬时超时）在主模型上阶梯等待重试，绝不切 3.8-flash！
            for attempt in range(max_attempts):
                if not skip_rate_limit:
                    elapsed = time.monotonic() - _last_call_ts_map.get(ws_k, 0.0)
                    if elapsed < min_interval:
                        await asyncio.sleep(min_interval - elapsed)
                req_payload = _build_payload(model_name, allow_thinking=use_thinking, level_override=cur_level)
                proxy_cfg = get_setting("gemini_proxy", "").strip()
                try:
                    resp = await smart_http_request(
                        "POST",
                        url,
                        proxy_setting=proxy_cfg,
                        timeout=90.0,
                        json=req_payload,
                        on_route_healed=lambda route_lbl: add_log(
                            "网络恢复",
                            f"连不上谷歌，已改走{route_lbl}",
                            "success",
                        ),
                    )
                    if not skip_rate_limit:
                        _last_call_ts_map[ws_k] = time.monotonic()
                except Exception as exc:
                    if not skip_rate_limit:
                        _last_call_ts_map[ws_k] = time.monotonic()
                    errors.append(f"{model_name} 网络超时/中断: {format_net_exception(exc)}")
                    wait_s = 2.0 if skip_rate_limit else min(45.0, 10.0 * (attempt + 1))
                    if attempt + 1 < max_attempts:
                        await asyncio.sleep(wait_s)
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
                    if (cur_level or effective_thinking) == "minimal":
                        cur_level = "low"
                        errors.append(f"{model_name} 不兼容 minimal 思考档位，已自动回退为 low")
                        continue
                    use_thinking = False
                    errors.append(f"{model_name} 不兼容 thinkingConfig，已自动回退默认思考参数")
                    continue

                if resp.status_code == 429:
                    if "PerDay" in body or "per day" in body.lower() or "daily" in body.lower():
                        ws_quota[model_name] = today
                        errors.append(f"{model_name} 今日免费额度已用完")
                        add_log("AI引擎", f"{model_name} 今日免费额度已用完，明天自动恢复", "warn")
                        break
                    wait_s = 5.0 if skip_rate_limit else min(60.0, 20.0 * (attempt + 1))
                    errors.append(f"{model_name} 每分钟限速 (429)，等待 {int(wait_s)} 秒后重试")
                    if attempt + 1 < max_attempts:
                        if not skip_rate_limit:
                            add_log("AI引擎", f"{model_name} 请求太快被限速，{int(wait_s)} 秒后重试", "warn")
                        await asyncio.sleep(wait_s)
                    continue

                if resp.status_code in (500, 502, 503, 504):
                    wait_s = busy_waits[min(attempt, len(busy_waits) - 1)]
                    errors.append(f"{model_name} 谷歌服务繁忙 ({resp.status_code})")
                    if attempt + 1 < max_attempts:
                        if not skip_rate_limit:
                            add_log("AI引擎", f"谷歌接口繁忙（{resp.status_code}），{int(wait_s)} 秒后重试", "warn")
                        await asyncio.sleep(wait_s)
                    continue

                if resp.status_code == 404:
                    errors.append(f"{model_name} 模型名不存在 (404)，请在系统设置检查模型名")
                    break

                if resp.status_code in (401, 402, 403):
                    msg_cn = (
                        "账单欠费或已达预算支出上限 (HTTP 402)"
                        if resp.status_code == 402
                        else f"API Key 无效或权限受限 (HTTP {resp.status_code})"
                    )
                    reason_str = f"{model_name} {msg_cn}，已暂停自动运行"
                    _fatal_billing_block_until_map[ws_k] = time.monotonic() + 1800.0
                    _fatal_billing_reason_map[ws_k] = reason_str
                    if not skip_rate_limit:
                        update_settings({"autopilot_enabled": "0"})
                        add_log(
                            "AI 暂停",
                            f"{model_name} {msg_cn}。自动运行已暂停，请到 Google AI Studio 检查账单和余额，再重新开启",
                            "warn",
                        )
                    raise RuntimeError(reason_str)

                # 400 等：请求参数问题，重试无意义
                raise RuntimeError(f"{model_name} 调用失败 HTTP {resp.status_code}: {body[:200]}")

        raise RuntimeError("；".join(errors[-3:]) or "Gemini 调用失败")

    if skip_rate_limit:
        return await _run_chain()
    async with _get_rate_lock(ws_k):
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


async def detect_catalog_language(file_bytes: bytes) -> str:
    """看一眼图册，返回正文的主要语言（中文名称），看不出时返回空"""
    if len(file_bytes) > 19 * 1024 * 1024:
        raise ValueError("图册超过 19MB，AI 看不了")
    parts = [
        {"inlineData": {"mimeType": "application/pdf", "data": base64.b64encode(file_bytes).decode("ascii")}},
        {"text": '这是一份产品图册。请判断里面给客户看的说明文字主要用哪种语言写，忽略品牌名、型号和单位。'
                 '有多种语言对照时，选最主要的非中文语言。严格返回 JSON：{"language": "语言的中文名称，例如 西班牙语；没有文字就留空"}'},
    ]
    res = await call_gemini_parts_json(parts, temperature=0.0, thinking_level="low", skip_rate_limit=True)
    return str(res.get("language") or "").strip()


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

    pinned = extract_pinned_country_from_prompt(user_prompt)
    pinned_rule = ""
    if pinned:
        if pinned["force_english"]:
            pinned_rule = (
                f"\n【🔒 严格锁定目标国】：用户明确指定仅开发【{pinned['country']}】本土买家（gl={pinned['gl']}），"
                f"所有搜索词均须限定在【{pinned['country']}】本土城市与公司，严禁混入阿联酋、美国、中国、印度等他国公司！"
            )
        else:
            pinned_rule = (
                f"\n【🔒 严格锁定单一目标国与当地母语（红线不可违背！）】：\n"
                f"- 本次任务仅开发【{pinned['country']}】本土进口商/批发商/分销商，gl 必须严格为 \"{pinned['gl']}\"，country 必须严格为 \"{pinned['country']}\"，language 必须严格为 \"{pinned['lang']}\"！\n"
                f"- **严禁生成纯英文搜索词**（用英文搜非英语国家会召回大量中国/印度/土耳其出口工厂的英文 SEO 软文广告页）！\n"
                f"- 请 100% 使用地道【{pinned['lang']}】词汇搭配【{pinned['country']}】本土各大主要商业城市名（例如沙特必须用阿拉伯语搭配 الرياض 利雅得 / جدة 吉达 / الدمام 达曼 / مكة 麦加 / الخبر 胡拜尔 / القصيم 卡西姆 / أبها 艾卜哈 等城市与 جملة 批发 / مستورد 进口商 / موزع 分销商 / مؤسسة تجارية 贸易行 / شركة أدوات منزلية 家居用品公司），并在网页搜索词末尾加上 `-alibaba -amazon -temu -aliexpress -china -india` 过滤电商平台与中印出口商！"
            )

    prompt = f"""你是一位精通全球小语种 B2B 搜索指令的外贸拓客专家。
【我方产品】：{product.get('name')} ({product.get('category_en')})
【产品卖点】：{product.get('selling_points')}
【默认市场参考】：{countries_hint}
【用户本次任务指令】：「{user_prompt}」
【当前搜索模式】：{mode_desc}{pinned_rule}{history_block}{refill_block}

要求：
1. 若用户在指令中明确提到了国家（例如“巴西”或“沙特阿拉伯”），则只针对用户指定的国家生成 100% 当地母语本土批发/进口商搜索词，绝不生成他国词汇或英文出口工厂词！
2. 【🚨 搜索词简洁度铁律】：每条 query 必须是 **3~6 个自然短语词 + 1 个商业城市名** 的简洁写法（例如沙特阿语：`تجار جملة أدوات منزلية بلاستيك الرياض`、`شركة استيراد صناديق تخزين جدة`），**严禁使用多层圆括号和成串的 `OR` 逻辑堆叠**（如 `("A" OR "B" OR "C") ("D" OR "E")` 会导致 Google 返回 0 结果）！
3. 若用户在指令中提到了具体想找几家客户（例如“10家”、“80家”、“50个”），请在 target_lead_limit 中输出该数字；若未限制则输出 0。
4. 生成 6 到 8 条不同切入角度、不同细分品类或本土商业城市组合的高精准度母语搜索词，确保不与历史重复。
严格输出 JSON：
{{
  "target_lead_limit": 0,
  "queries": [
    {{
      "country": "国家中文名（如 沙特阿拉伯 / 巴西 / 德国 / 波兰 / 墨西哥）",
      "gl": "两位小写国别码（如 sa / br / de / pl / mx / us）",
      "hl": "两位小写语言码（如 ar / pt / de / pl / es / en）",
      "language": "当地母语名称（如 阿拉伯语 (العربية) / 葡萄牙语 / 德语 / 波兰语 / 西班牙语）",
      "query": "具体的当地母语搜索关键词字符串"
    }}
  ]
}}"""
    res = await call_gemini_json(prompt, temperature=0.3, thinking_level="minimal")
    queries = res.get("queries") or []
    valid = []
    for q in queries[:8]:
        if q.get("query"):
            if pinned:
                country_cn = pinned["country"]
                gl_code = pinned["gl"]
                hl_code = pinned["hl"]
                lang_name = pinned["lang"]
            else:
                country_cn = q.get("country") or "美国"
                prof = get_country_profile(country_cn)
                gl_code = (q.get("gl") or prof.get("gl") or "us").lower()
                hl_code = (q.get("hl") or prof.get("hl") or "en").lower()
                lang_name = q.get("language") or prof.get("lang") or "英语"
            valid.append(
                {
                    "country": country_cn,
                    "gl": gl_code,
                    "hl": hl_code,
                    "language": lang_name,
                    "query": q["query"].strip(),
                }
            )
    return {
        "target_lead_limit": int(res.get("target_lead_limit") or 0),
        "pinned_country": pinned["country"] if pinned else "",
        "pinned_language": pinned["lang"] if pinned else "",
        "queries": valid,
    }


OUTREACH_STYLE_VARIANTS: List[Dict[str, str]] = [
    {
        "id": "natural_purchasing",
        "title_hint": (
            "采用【采购对接自然问询风】：标题只写「采购部联系 + 1~2个具体产品词」，像真实同事发的工作邮件，"
            "例如波兰语 `Pytanie o dział zakupów — pojemniki i kosze`、葡语 `Contato Compras — organizadores e potes`、"
            "阿语 `استفسار لقسم المشتريات — صناديق التخزين`、英语 `Purchasing contact — storage boxes & bins`。"
        ),
        "body_hint": (
            "开场风格 A：先随和打招呼并自然提及在贵司网站上看到了对方在卖的相关品类，紧接着第1~2句自然亮明"
            "「我是中国源头工厂（我方对外商号）的 {SENDER_NAME}，我们厂直接生产【2~3个最贴合对方的我方具体主打产品】」，再低门槛询问采购联系或能否发目录。"
        ),
    },
    {
        "id": "product_direct",
        "title_hint": (
            "采用【具体产品直入合作风】：标题直接写对方在卖的 1~2 个具体品类词 + 目录/合作，干净利落不带公司推销词，"
            "例如波兰语 `Kosze i pojemniki — katalog`、葡语 `Caixas organizadoras e potes — catálogo`、"
            "阿语 `صناديق تخزين وحافظات طعام — كتالوج`、英语 `Product catalog & wholesale inquiry`。"
        ),
        "body_hint": (
            "开场风格 B：第一句干脆实在地自我介绍「我是中国源头工厂（我方对外商号）的 {SENDER_NAME}，专门生产【2~3个最贴合对方的我方具体主打产品】」，"
            "第二句聊到贵司同类产品并顺嘴提一句我方工厂直供的核心供应链/装柜/定制优势，第三句客气问是否方便发目录和厂价单对比。"
        ),
    },
    {
        "id": "quick_question",
        "title_hint": (
            "采用【轻巧短问询风】：标题极简自然（3~6个当地词），带对方简短公司名或具体品类词，"
            "例如波兰语 `Krótkie pytanie — dział zakupów`、葡语 `Consulta rápida — compras`、"
            "阿语 `سؤال سريع لقسم المشتريات`、英语 `Quick question — purchasing`。"
        ),
        "body_hint": (
            "开场风格 C：极简三句话真人聊天口吻，开头轻快问好后用一句话亮明身份（中国源头工厂 + 我方对外商号，主产【2~3个我方核心具体产品】），"
            "说明看到贵司有做同类业务想发份最新目录给采购看下，最后礼貌询问采购同事联系或请对方顺手转交。"
        ),
    },
    {
        "id": "backup_supplier",
        "title_hint": (
            "采用【供应链品类对比风】：标题围绕具体产品供货/采购沟通，绝不写「中国工厂」，"
            "例如波兰语 `Współpraca — dział zakupów`、葡语 `Fornecimento direto — catálogo`、"
            "阿语 `توريد مباشر — لقسم المشتريات`、英语 `Supply inquiry — purchasing`。"
        ),
        "body_hint": (
            "开场风格 D：站在帮买家多留一个靠谱备选厂家的角度切入，前两句明确交代我们是中国源头工厂（我方对外商号），直接生产【2~3个我方核心具体产品】，"
            "支持结合我方核心卖点供货及按当地市场习惯定制贴牌，最后客气询问能否发份 PDF 图册留着比价参考。"
        ),
    },
]

_COLD_SUBJECT_PREFIX_PATTERNS = [
    re.compile(r"^\s*(?:direct\s+)?china\s+factory\s*[-—–:|/]\s*", re.IGNORECASE),
    re.compile(r"^\s*fabryka\s+w\s+chinach\s*[-—–:|/]\s*", re.IGNORECASE),
    re.compile(r"^\s*f[aá]brica\s+(?:direta\s+)?na\s+china\s*[-—–:|/]\s*", re.IGNORECASE),
    re.compile(r"^\s*f[aá]brica\s+(?:directa\s+)?en\s+china\s*[-—–:|/]\s*", re.IGNORECASE),
    re.compile(r"^\s*fabrik\s+in\s+china\s*[-—–:|/]\s*", re.IGNORECASE),
    re.compile(r"^\s*usine\s+en\s+chine\s*[-—–:|/]\s*", re.IGNORECASE),
    re.compile(r"^\s*fabbrica\s+in\s+cina\s*[-—–:|/]\s*", re.IGNORECASE),
    re.compile(r"^\s*مصنع\s*(?:مباشر\s*)?في\s+الصين\s*[-—–:|/]\s*"),
    re.compile(r"^\s*中国(?:源头)?工厂\s*[-—–:|/]\s*"),
]

_COLD_SUBJECT_SUFFIX_PATTERNS = [
    re.compile(
        r"\s*[\(（]\s*(?:pro[sś]ba\s+o\s+przekierowanie|przekierowanie|(?:do|dla)\s+dzia[lł]u\s+zakup[oó]w|dzia[lł]\s+zakup[oó]w|zakupy)\s*[\)）]\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s*[\(（]\s*(?:a/c\s+(?:setor\s+de\s+)?compras|setor\s+de\s+compras|compras|encaminhar(?:\s+para\s+compras)?|purchasing|forward\s+to\s+purchasing|please\s+forward)\s*[\)）]\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"\s*[\(（]\s*(?:تحويل\s+لقسم\s+المشتريات|لقسم\s+المشتريات|قسم\s+المشتريات|للمشتريات|طلب\s+تحويل|للتوريد)\s*[\)）]\s*$"
    ),
    re.compile(r"\s*[\(（]\s*(?:请求转发|请转采购部|转采购部|转发采购部)\s*[\)）]\s*$"),
]


def sanitize_cold_subject(subject: str) -> str:
    """代码层兜底：剥离生硬的『中国工厂 —』推销前缀与『（请求转发）』括号后缀，提升打开率与防群发指纹"""
    raw = (subject or "").strip()
    if not raw:
        return ""
    cleaned = raw
    for pat in _COLD_SUBJECT_PREFIX_PATTERNS:
        cleaned = pat.sub("", cleaned)
    for pat in _COLD_SUBJECT_SUFFIX_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = cleaned.strip(" -—–:|/")
    if len(cleaned) < 4:
        return raw
    # 若清理后拉丁字母首字母变为小写，顺手首字母大写更自然
    if cleaned[0].isascii() and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned


async def quick_prescreen_lead(
    lead: Dict[str, Any],
    product: Dict[str, Any],
    site_summary: str,
) -> Dict[str, Any]:
    """
    两段式省钱漏斗·第1关（宽进严出、极简思考 minimal）：
    在调用 Serper 深挖邮箱与 3000 字长写信大 Prompt 之前，仅花极少 Token 快速淘汰 100% 确定无关的铁废站；
    凡有一点可能对口或信息模糊拿不准的潜力买家一律放行（pass=True），确保几乎 0 漏杀的同时大幅砍低 API 与 Serper 成本！
    """
    target_country = (lead.get("country") or "").strip()
    country_clause = (
        f"本次目标开发国家严格限定为【{target_country}】；若网站明确总部在其他国家（如中国/印度/土耳其/越南/美国等非{target_country}企业），必须判 pass=false。"
        if target_country
        else ""
    )
    prompt = f"""你是外贸 B2B 买家初筛助手（坚持【宽进防漏杀】原则：宁可多放模糊网站进复审，绝不错杀任何潜在买家！）。
【我方出口产品】：{product.get('name')}（{product.get('category_en')}）
{country_clause}

【待初筛网站信息】：
- 公司/标题：{lead.get('company_name') or ''}
- 域名：{lead.get('domain') or ''}
- 摘要：{(lead.get('raw_snippet') or '')[:300]}
- 官网正文节选：
{(site_summary or '')[:1400]}

【仅淘汰以下 4 类 100% 确定无关的铁废站（输出 pass=false）】：
1. 行业完全风马牛不相及（如汽车、医疗器械、纯建筑重工/建材、IT软件、旅游酒店、餐饮外卖、金融保险、房地产、律所）；
2. 明确属于非目标国企业，或明确为中国/印度/土耳其/越南等面向全球出口的同行制造工厂/行业博客资讯页；
3. 政府机关、法院、学校、协会商会、新闻媒体、纯废塑料回收/造粒原料厂；
4. 明确只卖与塑料日用家居/收纳/厨卫/超市百货毫无关系的单一品（如纯服装鞋帽、纯电子数码）。

【宽进铁律】：只要网站有一点点可能经销日用家居、塑料制品、收纳整理、厨卫百货、超市商超供货、百货批发/进口贸易，或者官网抓取文字较少拿不准 → 必须输出 `"pass": true` 放行进入下一关精审！

仅输出极简 JSON：
{{"pass": true, "country": "识别所在国中文名", "reason": "15字以内简短理由"}}"""
    try:
        res = await call_gemini_json(prompt, temperature=0.1, thinking_level="minimal")
        passed = bool(res.get("pass", True))
        return {
            "pass": passed,
            "country": (res.get("country") or "").strip(),
            "reason": (res.get("reason") or "").strip() or ("通过宽进初筛" if passed else "行业或国别明显不符"),
        }
    except Exception:
        # 任何网络波动或解析异常默认放行，绝不误杀潜在有效客户
        return {"pass": True, "country": "", "reason": "初筛异常自动放行防漏杀"}


async def evaluate_and_write_outreach(lead: Dict[str, Any], product: Dict[str, Any]) -> Dict[str, Any]:
    email = lead.get("email") or ""
    email_role = lead.get("email_role") or "general"
    contact_person = lead.get("contact_person") or ""
    brand_name = product.get("brand_name") or product.get("name") or ""
    sig_template = product.get("sender_signature") or f"{{SENDER_NAME}} | {{SENDER_TITLE}}\n{brand_name}"
    style_variant = random.choice(OUTREACH_STYLE_VARIANTS)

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

    target_country = (lead.get("country") or "").strip()
    prof_target = get_country_profile(target_country)
    expected_lang = (lead.get("language") or prof_target.get("lang") or "").strip()
    site_lang_hint = detect_site_language_hint(lead.get("site_summary") or "", lead.get("raw_snippet") or "", expected_lang)
    from_table = is_table_contact(lead)
    country_strict_clause = (
        "\n- 【名单客户】：这家公司和联系人由我方人工选定，请认真背调并写好开发信。总部在别国、官网抓不到内容、不确定对方职位，都不能作为淘汰理由；"
        "只有确实是生产出口同行、政府机构、物流货代，或主营与我方产品毫无关系时才评 C。零售连锁、超市、家居百货、厨具和礼品商都算对口。country 如实填写即可。"
        if from_table
        else f"\n- 【🚨 跨国跑偏一票否决（铁律）】：本次任务严格限定仅开发【{target_country}】本土企业！"
        f"请仔细核对网站地址、电话区号、域名后缀与公司简介：如果该企业实际总部位于其他国家（例如中国、印度、土耳其、阿联酋、美国、英国等非【{target_country}】本土企业），哪怕它自称“产品出口或业务覆盖{target_country}/中东”，也必须无条件评为 \"C\" 级淘汰（并在 country 字段如实填其真实所在国如 中国/印度/阿联酋/美国）！"
        if target_country
        else ""
    )
    local_lang_label = expected_lang or "该国当地官方母语"
    lang_strict_clause = (
        f"【🌍 全球客户实际语言智能适配（不要按国家一刀切！）】：\n"
        f"   - 系统初判参考：{site_lang_hint}\n"
        f"   - 决策准则：请仔细观察上方【官网抓取正文摘要】与【目标联系邮箱/负责人姓名】——\n"
        f"     ① 若该公司官网主要以**英文**展示，或目标联系人/国际采购部明显为外籍人士（例如中东沙特/阿联酋/卡塔尔的印度、巴基斯坦、菲律宾、欧美籍采购经理，或欧洲/东南亚/拉美用英文办公的跨国大型进口商），请直接用简洁地道的 **英语** 撰写标题、第1封与第2封跟进信，并在 JSON 的 `language` 字段如实填 `\"英语\"`！\n"
        f"     ② 若该公司官网主要以**当地母语（{local_lang_label}）**展示或属本土传统批发商/家族企业，请用纯正自然口语化的 **【{local_lang_label}】** 撰写，并在 `language` 字段如实填 `\"{local_lang_label}\"`！\n"
        f"     ③ 严禁写错成无关第三国语言或中文；且 `subject`、`body_foreign`、`followup_body_foreign` 三者必须保持同一种语言，并与 `language` 字段 100% 一致！"
    )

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
- 目标国家要求：{target_country or '请根据网站内容和域名后缀识别'}
- 所在国参考母语：{expected_lang or '当地母语'}（请结合下方官网实际语言与联系人背景，在当地母语与英语之间智能选最对口的一种）
- 线索来源：{lead.get('source')} | 摘要：{lead.get('raw_snippet')}
- {'收件人姓名（邮箱就是此人的，开头请自然称呼其名字）' if from_table and contact_person else '官网负责人姓名'}：{contact_person or '未知'}
- 目标联系邮箱：{email} （初步角色：{email_role}）
- 官网抓取正文摘要：
{lead.get('site_summary') or '（请结合公司名与摘要判断）'}

【严格分级标准（公司对口度 + 国家归属 + 邮箱含金量三重考核！）】：
- "A" 级（80~100分，双满分王炸）：必须同时满足 ① 公司确实是目标国家本土进口商/批发商/分销商/大型连锁买家；且 ② 当前目标联系邮箱（{email}，初步角色：{email_role}）确实属于『一手采购部 / 进口部 / 供应商管理 / 老板高管个人直属邮箱』（如 compras@, purchasing@, import@, einkauf@, fornecedores@, diretor@ 等）！
- "B" 级（55~79分，对口潜力池 / 求引荐池）：① 公司确属目标国家本土对口买家，但当前只拿到了销售部（vendas@/sales@）、售后客服（sac@/atendimento@）或前台总机（info@/contato@）邮箱，尚未拿到一手采购邮箱（最高封顶只能给 B 级，绝不能给 A 级！）；或者 ② 公司属于目标国本土自有品牌商/区域零售连锁，有贴牌补充采购潜力。
- "C" 级（0~54分，绝对淘汰不发信，邮件字段全留空字符串）：① **任何国家的生产制造出口同行工厂**（尤其是中国工厂、印度工厂、土耳其工厂、越南工厂等面向全球出口招代理的 Manufacturer / Factory / Exporter，或行业科普博客/文章页）；② **任何政府机构、法院/律所/司法机关、行业协会/商会、监管局、非营利组织/图书馆，或当前目标联系邮箱属于法务/律师/数据隐私官(DPO/IOD/ADO/DSB/RODO/LGPD/KVKK等)/人事招聘/投诉理赔/媒体公关/财务账单部门**；③ 国际物流货代、B2B 撮合平台/黄页、完全不相关行业；④ **跨国跑偏企业**（不在本次指定的目标国家内）。{country_strict_clause}

【写信铁律（仅当评为 A 或 B 级时生成邮件，C 级所有邮件字段必须严格输出空字符串 ""）】：
1. 语言选择：{lang_strict_clause}
2. 【高打开率自然标题 + 严禁推销指纹（极重要！）】：
   - 本次随机风格指令（防群发指纹）：{style_variant['title_hint']}
   - **标题红线禁令**：标题严禁以“中国工厂 / China Factory / Fabryka w Chinach / Fábrica na China / مصنع في الصين”等强推销标签开头！也严禁在标题末尾加括号后缀如 `(prośba o przekierowanie)` / `(请求转发)` / `(A/C Compras)` / `(Purchasing)`！
   - 标题长度控制在 **3~8 个当地词以内**，自然简短得像真实业务同事日常发来的工作邮件，让收件人愿意点开看；「我们是中国源头工厂」留到正文前两句里自然亮明！
3. 【极强真人感 + 正文必亮明中国工厂与主营 + 句式轮换去指纹】：
   - 本次随机表达切入角度：{style_variant['body_hint']}
   - 正文前两句必须让客户一秒看懂两件事：① **我们是中国直供源头工厂**（绝不能含糊写成泛泛的“制造商”让老外以为你在当地）；② **我们具体生产什么产品**（比如塑料收纳箱、食品级密封保鲜盒、塑料垃圾桶等具体品名）。
   - **全面禁止 AI 群发腔黑话**：禁止出现「怀着浓厚兴趣浏览了贵司 (vimos com interesse / visited with great interest)」「我们是领先供应商 (leading manufacturer)」「括号堆叠卖点 (OEM/FOB/PP/PET)」「公文官腔长难句」。改用真人业务员「我 (`I` / `Eu` / `أنا`)」的随和实在聊天口吻，短句为主。
   - 第1封纯文本防进垃圾箱，正文不要带 http:// 网址链接；末尾落款请使用上方提供的落款模板，保留 `{{SENDER_NAME}}` 和 `{{SENDER_TITLE}}` 占位符不要擅自替换成别人名字！
4. 策略指令：{role_instruction}
5. 【第1封严禁群发感】：第1封开发信（body_foreign 和 body_cn）只到落款结束为止，**绝对不要附带**“如不希望再收到此类邮件/退订/不再打扰”之类生硬客套免责声明，保持像真人业务员 1 对 1 手写发送的自然商务语气！
6. 同步生成 5 天未回时的第 2 封同线程简短当地母语跟进信（35~55词，同样使用第一人称随和提醒“嗨，顺便问一下上次我发的中国工厂目录你们看到没”，并保留 `{{SENDER_NAME}}` 占位符）；**仅在这第 2 封的落款后**，用当地自然口语附上一句温和体贴的人话版收尾（例如意为“如果暂时不考虑从中国补货也没关系，回我一声我就不多打扰啦”），切忌使用冰冷的群发退订模板语。

请严格返回以下 JSON：
{{
  "country": "如实识别出的该企业实际所在国家中文名（如 沙特阿拉伯 / 巴西 / 德国 / 中国 / 印度 / 阿联酋 / 美国）",
  "language": "本次实际撰写的语言名称（C级留空；A/B级按实际写信语种如实填，例如 英语 / 阿拉伯语 (العربية) / 葡萄牙语 / 波兰语）",
  "grade": "A 或 B 或 C",
  "score": 88,
  "grade_reason": "用一两句通俗中文说明这家公司位于哪国、主营什么、为什么评为该等级",
  "outreach_angle": "direct_pitch 或 referral_ask 或 general_route",
  "subject": "当地母语邮件标题（C级留空）",
  "body_foreign": "发给客户的完整当地母语第1封邮件正文（C级留空；末尾含 {{SENDER_NAME}} 占位符落款，不含退订/免打扰声明）",
  "subject_cn": "邮件标题的中文翻译（C级留空）",
  "body_cn": "第1封邮件正文的中文对照翻译（C级留空；不含退订/免打扰声明）",
  "followup_body_foreign": "5天未回时的第2封简短母语跟进正文（C级留空；落款后附温和自然人话版不打扰收尾）",
  "followup_body_cn": "第2封跟进正文的中文翻译（C级留空）"
}}"""

    # 成本与质量黄金平衡：占多数的普通/同事邮箱及淘汰筛选用 low 思考（立省 55%+ 昂贵思考输出 Token），一手采购大鱼用 medium 精雕细琢
    target_thinking = "medium" if email_role == "buyer" else "low"
    res = await call_gemini_json(prompt, temperature=0.4, thinking_level=target_thinking)

    # 代码层语言一致性保险：允许按客户官网实际语言使用「当地母语」或「英语」，但若出现大段中文或与声明语种严重不符时自动纠偏！
    res_grade = str(res.get("grade") or "C").upper().strip()
    ai_country = (res.get("country") or "").strip()
    chosen_lang = (res.get("language") or "").strip() or expected_lang or "英语"
    if (
        res_grade in ("A", "B")
        and is_country_matching_target(ai_country, target_country)
        and (res.get("body_foreign") or "").strip()
        and not verify_outreach_language_match(expected_lang, res.get("body_foreign", ""), chosen_lang, allow_english=True)
    ):
        fix_target_lang = expected_lang if (expected_lang and chosen_lang != "英语") else "英语"
        fix_prompt = f"""请将下面这封写给【{target_country or ai_country}】客户的开发信标题、第1封正文和第2封跟进信，完整改写为纯正地道口语化的【{fix_target_lang}】（严禁出现中文正文！必须原样保留落款里的 {{SENDER_NAME}} 和 {{SENDER_TITLE}} 占位符与英文落款模板）。

原标题：{res.get('subject', '')}
原第1封正文：
{res.get('body_foreign', '')}
原第2封跟进正文：
{res.get('followup_body_foreign', '')}

严格输出 JSON：
{{
  "subject": "纯正【{fix_target_lang}】邮件标题",
  "body_foreign": "纯正【{fix_target_lang}】第1封正文（末尾保留原落款模板与 {{SENDER_NAME}} 占位符）",
  "followup_body_foreign": "纯正【{fix_target_lang}】第2封跟进正文（末尾保留 {{SENDER_NAME}} 占位符）"
}}"""
        try:
            fixed = await call_gemini_json(fix_prompt, temperature=0.25, thinking_level="low", skip_rate_limit=True)
            if fixed.get("body_foreign") and verify_outreach_language_match(fix_target_lang, fixed["body_foreign"], fix_target_lang, allow_english=True):
                res["subject"] = fixed.get("subject") or res.get("subject", "")
                res["body_foreign"] = fixed["body_foreign"]
                if fixed.get("followup_body_foreign"):
                    res["followup_body_foreign"] = fixed["followup_body_foreign"]
                res["language"] = fix_target_lang
        except Exception:
            pass
    # 代码层终极标题去推销指纹保险：无论主模型或语言纠偏返回何种标题，均剥离生硬的「中国工厂 —」前缀与「（请求转发）」括号后缀
    if res_grade in ("A", "B") and (res.get("subject") or "").strip():
        res["subject"] = sanitize_cold_subject(res["subject"])
    if res_grade in ("A", "B") and (res.get("subject_cn") or "").strip():
        res["subject_cn"] = sanitize_cold_subject(res["subject_cn"])
    return res


def _strip_quoted_reply_thread(reply_text: str) -> str:
    """剥离邮件下方引用的历史回复/转发头（西/葡/英/德/法/波 Outlook & Gmail 引用块），只保留客户本次新写内容"""
    if not reply_text:
        return ""
    lines = reply_text.splitlines()
    kept: List[str] = []
    quote_markers = (
        re.compile(r"^-{2,}\s*(?:forwarded message|original message|mensaje reenviado|mensagem encaminhada|ursprüngliche nachricht)\s*-{2,}$", re.IGNORECASE),
        re.compile(r"^(?:de|from|von|od)\s*:\s*.+<[^>]+@[^>]+>", re.IGNORECASE),
        re.compile(r"^(?:enviado el|enviado em|sent|gesendet|wysłano)\s*:", re.IGNORECASE),
        re.compile(r"^(?:on .+ wrote:|em .+ escreveu:|el .+ escribió:|am .+ schrieb .+:?|w dniu .+ napisa[lł](?:a)?:?)$", re.IGNORECASE),
    )
    for ln in lines:
        s = ln.strip()
        if any(pat.match(s) for pat in quote_markers):
            break
        kept.append(ln)
    return "\n".join(kept).strip()


def _extract_fallback_referral_email(
    reply_text: str,
    sender_email: str = "",
    own_email: str = "",
    orig_lead_email: str = "",
) -> str:
    """代码层兜底：仅从客户本次新写回复正文（剥离下方转发/引用头）中提取真正新提供的采购邮箱，绝不误抓原联系邮箱或引用头邮箱"""
    fresh_text = _strip_quoted_reply_thread(reply_text)
    if not fresh_text:
        return ""
    skip = {
        (sender_email or "").strip().lower(),
        (own_email or "").strip().lower(),
        (orig_lead_email or "").strip().lower(),
    }
    for m in re.finditer(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15}", fresh_text):
        em = m.group(0).strip().lower()
        if em in skip or em.endswith(("@yingsunplastics.com", "@yingshunplastics.com")):
            continue
        if any(k in em for k in ("noreply", "no-reply", "mailer-daemon", "postmaster", "unsubscribe")):
            continue
        return em
    return ""


async def analyze_incoming_reply(
    lead: Dict[str, Any],
    product: Dict[str, Any],
    reply_subject: str,
    reply_text: str,
    sender_person_name: str = "Jay",
    sender_email: str = "",
    maybe_auto_ack: bool = False,
) -> Dict[str, Any]:
    brand = product.get("brand_name") or product.get("name") or "China Direct Factory"
    # 仅当邮件特征像系统回执时才多给一个选项，正常来信绝不可能被归为自动回执
    auto_ack_option = (
        '\n- "auto_ack"：系统自动发出的收件确认、工单编号通知或营销群发，全文没有真人针对我方来信写的内容。'
        "本邮件带有自动发送特征，请仔细辨别：客服系统转发的真人答复也有同样特征，只要出现任何真人写的询问、要求或答复，就不要选它"
        if maybe_auto_ack
        else ""
    )
    orig_lead_email = (lead.get("email") or "").strip().lower()
    fresh_reply_only = _strip_quoted_reply_thread(reply_text)
    prompt = f"""你是一位拥有 15 年外贸 B2B 跟单转化经验的专家。请分析海外客户回信意图、翻译成中文，并用我方对应业务员身份（{sender_person_name} | {brand}）预拟最精准的新邮件标题与地道商务正文草稿。

【我方身份与产品】：{brand}（中国源头工厂 / China Direct Factory）· 主营：{product.get('name')} ({product.get('category_en')})
【核心卖点】：{product.get('selling_points')}
【客户公司】：{lead.get('company_name')} ({lead.get('country')} · 历史沟通语言：{lead.get('language') or '当地母语'})
【我方最初发信邮箱（老前台/原邮箱，绝不是新采购邮箱！）】：{orig_lead_email}
【本次回信发件人邮箱】：{sender_email or orig_lead_email}
【客户最新回信标题】：{reply_subject}
【客户本次新写回复正文（已剥离下方历史引用）】：
{(fresh_reply_only or reply_text)[:2500]}

意图分类（{5 if maybe_auto_ack else 4}选1）：
- "interested"：索要目录/报价单、询问 MOQ/产品细节、表达合作意向，或仅告知「已帮您内部转发给相关部门」但并未提供新的采购邮箱
- "referral"：仅当对方在本次新写回复正文中**明确给出了一个新的采购/对接邮箱地址**（绝不能把下方转发头里的老邮箱 {orig_lead_email} 或发件人自己 {sender_email} 当作新邮箱！）
- "ooo"：自动休假回复
- "unsubscribe"：明确拒绝或要求退订{auto_ack_option}

【🚨 极其重要的草稿撰写分流规则（绝不能写错对象！）】：
1. **只有当对方在新回复正文里明确提供了新采购邮箱（`extracted_referral_email` 非空且不等于 {orig_lead_email} 和 {sender_email}）时，才按 "referral" 写给新采购**：
   - 你预拟的 `draft_reply_subject` 和 `draft_reply_foreign` 的**收件对象必须是那位『被引荐的新采购负责人 / 采购部』，绝对不是刚才回信的业务员/客服！**
   - **严禁**称呼刚才回信的业务员名字，**严禁**写「谢谢您帮忙转介绍/请帮忙转交采购」这种对着旧客服说的话！
   - 开头直接礼貌称呼**新采购负责人姓名**（如果来信里提到了，如 José Augusto；若未提姓名则称呼贵司采购部 / Purchasing Team）；
   - 第 1 句自然借势背书：点明是**贵司同事（如原发信人姓名或客服/业务团队）推荐我直接联系您**；
   - 第 2~3 句直接切换为**面向一手采购决策人的直推话术（Buyer Pitch）**：自然亮明我们是**中国源头工厂 {brand}**，直接生产塑料收纳箱、食品密封保鲜盒、塑料垃圾桶等家居塑料品；说明随信附上了最新 PDF 产品目录，点出工厂直供、套叠装柜省海运费、支持混装整柜和贴牌定制的实在优势；最后低门槛询问哪几款贴合贵司渠道，方便为您核算对应型号的 FOB 厂价单。
   - **标题 `draft_reply_subject`**：为这位新采购生成一条全新的干净专业商务标题（3~8 词，**绝不带 `Re:`**，可自然融入「同事引荐 / 采购对接 + 核心产品目录」），与之前给客服求引荐的旧标题彻底区分开！
   - 语言选择：优先跟随客户本次回信所用语言（若来信为英文或新采购联系人明显为外籍英文办公则用英语，否则用地道当地商务母语）。
2. **如果对方只是回复「已帮您内部转发给相关部门」但没提供新邮箱，或者直接询盘/要目录**：
   - `intent` 填 `"interested"`，`extracted_referral_email` 严格留空 `""`，`draft_reply_subject` 留空 `""`；
   - 正常礼貌回复当前发件人（例如感谢帮忙内部转交，顺手附上最新 PDF 产品目录方便其一并转给采购同事参考）。
3. **落款铁律**：落款必须严格签 `{sender_person_name} | {brand}`，严禁签成其他业务员名字！

严格输出 JSON：
{{
  "intent": "interested 或 referral 或 ooo 或 unsubscribe{' 或 auto_ack' if maybe_auto_ack else ''}",
  "summary_tag": "6~10字中文摘要（如：转介采购邮箱及联系人 / 已内部转交相关部门）",
  "body_cn": "客户本次新写回信的准确中文翻译（无需翻译下方历史转发头）",
  "extracted_referral_email": "仅当对方在本次新写回复正文里明确给出全新采购/对接邮箱时填写，否则严格空字符串",
  "extracted_referral_name": "若对方提到了新采购负责人姓名则提取，否则空字符串",
  "draft_reply_subject": "仅当 extracted_referral_email 非空时生成面向新采购的全新专业商务标题（不带Re:）；其他情况留空字符串",
  "draft_reply_foreign": "预拟的完整正式外语邮件正文（落款签 {sender_person_name} | {brand}）",
  "draft_reply_cn": "上述回复草稿的完整准确中文对照翻译（供我方业务员直接核对意思）"
}}"""
    res = await call_gemini_json(prompt, temperature=0.3, thinking_level="low")
    if res.get("intent") == "auto_ack" and not maybe_auto_ack:
        res["intent"] = "interested"

    # 代码层终极防误抓护栏：严禁把原联系邮箱(如 hola@)、当前发件人、我方邮箱或仅出现在下方历史引用头里的邮箱误判成「新采购邮箱」！
    cur_ref = (res.get("extracted_referral_email") or "").strip().lower()
    forbidden_refs = {orig_lead_email, (sender_email or "").strip().lower()}
    fresh_low = fresh_reply_only.lower()
    if cur_ref:
        if (
            cur_ref in forbidden_refs
            or cur_ref.endswith(("@yingsunplastics.com", "@yingshunplastics.com"))
            or (fresh_low and cur_ref not in fresh_low)
        ):
            cur_ref = ""
            res["extracted_referral_email"] = ""
            res["draft_reply_subject"] = ""
            if res.get("intent") == "referral":
                res["intent"] = "interested"

    if res.get("intent") == "referral" and not cur_ref:
        fb_em = _extract_fallback_referral_email(
            reply_text,
            sender_email=sender_email,
            orig_lead_email=orig_lead_email,
        )
        if fb_em:
            res["extracted_referral_email"] = fb_em
        else:
            # 确认对方只是口头说“已转发相关部门”并未给新邮箱 -> 修正为 interested，不触发假转介横幅
            res["intent"] = "interested"
            res["draft_reply_subject"] = ""
    return res


async def generate_referral_buyer_pitch(
    lead: Dict[str, Any],
    product: Dict[str, Any],
    buyer_email: str,
    buyer_name: str = "",
    referrer_email: str = "",
    inbound_text: str = "",
    sender_person_name: str = "Jay",
) -> Dict[str, str]:
    """
    针对客户转介绍提供的新采购邮箱，专项生成面向『新采购决策人』的新邮件标题、地道外语正文与中文对照翻译
    （自然引用原同事转介背书 + 中国源头工厂直推产品目录与 FOB 阶梯报价，告别写给旧业务的错位话术！）
    """
    brand = product.get("brand_name") or product.get("name") or "China Direct Factory"
    target_lang = (lead.get("language") or "").strip() or "客户来信所用商务语言"
    prompt = f"""你是一位拥有 15 年实战经验的外贸 B2B 采购开发专家。
刚才客户公司（{lead.get('company_name')}，{lead.get('country')}）的前台/业务同事（{referrer_email or lead.get('email')}）回信把我们**转介绍**给了真正负责采购的同事！
现在我们要直接给这位**新采购负责人**发一封全新的专属开发信（随信会附带我方最新 PDF 产品目录）。

【我方身份】：{sender_person_name} | Export Manager，来自 **中国源头工厂 {brand}**
【主营产品与卖点】：{product.get('name')} ({product.get('category_en')})
{product.get('selling_points')}
【新采购目标邮箱】：{buyer_email}
【新采购联系人姓名（若已知）】：{buyer_name or '请优先从下方转介绍原信中识别，若无则自然称呼贵司采购部/采购经理'}
【客户公司官网背调摘要】：
{(lead.get('site_summary') or '')[:1200]}
【对方同事转介绍来信原文（仅供提取引荐人姓名、新采购姓名及语言风格参考）】：
{(inbound_text or '')[:1800]}

【🚨 撰写铁律】：
1. **收件对象 100% 锁定为新采购决策人（{buyer_email}）**：
   - 开头直接称呼新采购负责人姓名（若原信中提到了如 José Augusto，必须直接写他的名字；否则称呼贵司采购团队）；
   - **绝对禁止**对着之前联系的客服/业务员说话，**绝对禁止**写「谢谢您帮我转介绍」！
2. **自然借势「同事引荐背书」**：
   - 第 1 句自然轻松点出：是贵司同事（如果原信有署名如 Eliza 就写出名字，否则说贵司团队/客服同事）建议我直接把我们工厂的目录发给您看。
3. **直击采购决策人痛点（75~110 词，真人业务员随和实在口吻，拒绝 AI 官腔）**：
   - 清晰亮明我们是**中国源头工厂 {brand}**，直接生产塑料收纳箱、食品密封保鲜盒、塑料垃圾桶等塑料日用家居；
   - 告知附件已附上最新 PDF 产品目录；
   - 简明点出采购最关心的 2 个实在优势：工厂直供厂价、可套叠装柜大幅省海运费、支持混装整柜与按贵司渠道 OEM 定制；
   - 低门槛收尾：方便先看下目录里有没有贴合贵司今年采购计划的款式，告诉我感兴趣型号我立刻给您算对应 FOB 阶梯价和装箱数。
4. **标题要求**：
   - 生成一条全新的高打开率自然商务标题（3~8 词，**绝不带 `Re:`**，绝不写「中国工厂 —」推销前缀），例如「同事引荐 — 最新产品目录」或「[客户公司简称] 采购部 — 产品目录与报价」。
5. **语言选择**：
   - 智能适配：如果原转介绍来信是英文，或新采购邮箱/姓名明显属于外籍英文办公，用简洁地道**英语**；否则用客户所在国地道商务母语（参考：{target_lang}）。
6. **落款铁律**：末尾落款必须严格签 `{sender_person_name} | {brand}`（并附简洁职务/WhatsApp 若产品档案有）。

严格输出 JSON：
{{
  "detected_buyer_name": "从上下文或邮箱识别出的新采购姓名（若无留空）",
  "subject": "面向新采购的全新商务邮件标题（不带 Re:）",
  "subject_cn": "新标题的中文翻译",
  "body_foreign": "面向新采购决策人的完整正式外语正文（含 {sender_person_name} | {brand} 落款）",
  "body_cn": "上述正文的完整准确简体中文对照翻译"
}}"""
    return await call_gemini_json(prompt, temperature=0.35, thinking_level="low", skip_rate_limit=True)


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
    t_lv = "minimal" if live_mode else "low"
    return await call_gemini_json(prompt, temperature=0.35, thinking_level=t_lv, skip_rate_limit=True)


async def translate_foreign_to_chinese(foreign_text: str, lead: Dict[str, Any]) -> Dict[str, str]:
    prompt = f"""你是一位资深外贸翻译专家。请将下面这段准备发给海外客户（{lead.get('company_name')} · {lead.get('country')}）的外语商务邮件全文，准确自然地翻译成简体中文供外贸业务员审阅核对：

「{foreign_text}」

严格输出 JSON：
{{
  "chinese_text": "完整准确、通顺易懂的简体中文翻译"
}}"""
    return await call_gemini_json(prompt, temperature=0.2, thinking_level="minimal", skip_rate_limit=True)
