import asyncio
import ctypes
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from .ai_engine import (
    analyze_incoming_reply,
    evaluate_and_write_outreach,
    extract_pinned_country_from_prompt,
    generate_localized_search_queries,
    get_country_profile,
    is_country_matching_target,
    quick_prescreen_lead,
    sanitize_cold_subject,
    translate_foreign_to_chinese,
    verify_outreach_language_match,
)
from .auth import list_active_workspace_ids
from .config import COUNTRY_PROFILES, get_current_workspace, is_cloud_mode, workspace_context
from .database import (
    add_log,
    check_already_contacted_before_send,
    get_active_product,
    get_conn,
    get_setting,
    init_db,
    is_corporate_email_duplicate,
    is_domain_or_company_duplicate,
    now_str,
    row_to_dict,
    rows_to_list,
    update_settings,
)
from .mailer import (
    derive_sender_person_from_email,
    fetch_recent_inbox_messages,
    is_customer_daytime,
    mark_account_temporary_error,
    pick_available_account,
    render_account_placeholders,
    send_email_via_account,
    send_webhook_notification,
)
from .scraper import (
    check_chinese_competitor_signals,
    clean_and_rank_emails,
    deep_hunt_emails_via_google,
    extract_root_domain,
    get_invalid_email_reason,
    is_blocked_platform,
    is_conflicting_country_cctld,
    is_exporter_seo_article_or_competitor,
    is_invalid_email_address,
    is_official_or_government_domain,
    lookup_website_for_customs_company,
    scrape_company_website,
    serper_google_search,
)


def _extract_target_limit_from_prompt(prompt_text: str) -> int:
    """从中文指令中硬核兜底提取目标客户数（如 跑80家 / 再找59个），防止 AI 偶发返回 0 导致首轮跑完停工"""
    txt = (prompt_text or "").strip()
    if not txt:
        return 0
    action_matches = re.findall(
        r"(?:再找|再跑|补跑|补充|追加|只跑|只要|找|跑|开发|来)\s*(\d{1,4})\s*(?:家|个|封|条|位|名)",
        txt,
    )
    if action_matches:
        return max(1, min(2000, int(action_matches[-1])))
    any_matches = re.findall(r"(\d{1,4})\s*(?:家|个|封|条|位|名)", txt)
    if any_matches:
        return max(1, min(2000, int(any_matches[-1])))
    return 0


class AutopilotWorker:
    """
    全自动挂机核心调度器：
    1. 管理 macOS 原生 caffeinate 防休眠进程
    2. 自动执行搜索任务 -> 官网穿透与邮箱提取 -> Gemini 4 Hydrogen 分级与双模板写信
    3. 自动执行多 Gmail 错峰发第 1 封 -> 5 天未回原邮箱跟进第 2 封
    4. 定时轮询所有收件箱 IMAP -> 发现回信立即熔断后续跟进并推送群机器人
    """

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._caffeinate_proc: Optional[subprocess.Popen] = None
        self._ws_states: Dict[str, Dict[str, Any]] = {}

    def _state(self, ws_id: Optional[str] = None) -> Dict[str, Any]:
        key = (ws_id or get_current_workspace() or "__desktop__") if is_cloud_mode() else "__desktop__"
        st = self._ws_states.get(key)
        if st is None:
            st = {
                "last_imap_poll": 0.0,
                "did_initial_deep_scan": False,
                "last_poll_bounces": 0,
                "current_stage": "待命",
                "bootstrapped": False,
            }
            self._ws_states[key] = st
        return st

    @property
    def current_stage(self) -> str:
        return self._state()["current_stage"]

    @current_stage.setter
    def current_stage(self, val: str) -> None:
        self._state()["current_stage"] = val

    @property
    def last_poll_bounces(self) -> int:
        return int(self._state().get("last_poll_bounces", 0))

    @last_poll_bounces.setter
    def last_poll_bounces(self, val: int) -> None:
        self._state()["last_poll_bounces"] = int(val)

    def sync_sleep_prevention(self) -> None:
        if is_cloud_mode():
            return
        enabled = get_setting("autopilot_enabled", "0") == "1"
        prevent = get_setting("prevent_sleep", "1") == "1"
        should_hold = enabled and prevent

        if sys.platform == "win32":
            try:
                # ES_CONTINUOUS (0x80000000) | ES_SYSTEM_REQUIRED (0x00000001)
                flag = 0x80000001 if should_hold else 0x80000000
                ctypes.windll.kernel32.SetThreadExecutionState(flag)
            except Exception:
                pass
            return

        if should_hold and (self._caffeinate_proc is None or self._caffeinate_proc.poll() is not None):
            try:
                self._caffeinate_proc = subprocess.Popen(
                    ["/usr/bin/caffeinate", "-i"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                self._caffeinate_proc = None
        elif not should_hold and self._caffeinate_proc is not None:
            try:
                self._caffeinate_proc.terminate()
            except Exception:
                pass
            self._caffeinate_proc = None

    def _bootstrap_current_workspace(self) -> None:
        st = self._state()
        if st.get("bootstrapped"):
            return
        init_db()
        requeued_cnt = 0
        gov_cleaned = 0
        subj_cleaned = 0
        with get_conn() as conn:
            conn.execute("UPDATE search_tasks SET status = 'running' WHERE status = 'paused'")
            pending_rows = conn.execute(
                "SELECT id, company_name, email, subject, subject_cn FROM leads WHERE status IN ('queued', 'standby_b')"
            ).fetchall()
            for pr in pending_rows:
                if pr["email"] and is_invalid_email_address(pr["email"]):
                    conn.execute(
                        "UPDATE leads SET status = 'discovered', email = '', grade = 'PENDING', grade_reason = '原邮箱属招聘/法务部门，已自动退回重新深挖业务邮箱' WHERE id = ?",
                        (pr["id"],),
                    )
                    requeued_cnt += 1
                    continue
                raw_s = pr["subject"] or ""
                raw_scn = pr["subject_cn"] or ""
                clean_s = sanitize_cold_subject(raw_s)
                clean_scn = sanitize_cold_subject(raw_scn)
                if clean_s != raw_s or clean_scn != raw_scn:
                    conn.execute(
                        "UPDATE leads SET subject = ?, subject_cn = ? WHERE id = ?",
                        (clean_s, clean_scn, pr["id"]),
                    )
                    subj_cleaned += 1
            ungraded_rows = conn.execute(
                "SELECT id, domain FROM leads WHERE status IN ('discovered', 'scraped', 'customs_need_web') AND domain != ''"
            ).fetchall()
            for ur in ungraded_rows:
                if is_blocked_platform(ur["domain"]):
                    conn.execute(
                        "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = '本地0成本拦截：政府/教育机构域名 (.gov/.gob/.edu)' WHERE id = ?",
                        (ur["id"],),
                    )
                    gov_cleaned += 1
        if requeued_cnt > 0:
            add_log("队列净化", f"已自动拦截 {requeued_cnt} 家招聘/法务邮箱(vagas/lgpd)，重新为您深挖真实业务与采购邮箱", "info")
        if subj_cleaned > 0:
            add_log("标题优化", f"已自动清洗 {subj_cleaned} 条待发队列历史标题，去除生硬的「中国工厂 —」前缀与转发括号，提升打开率", "success")
        if gov_cleaned > 0:
            add_log("政府拦截", f"本地0成本自动清除了 {gov_cleaned} 个政府/教育站点(.gov/.gob)，不消耗 AI 额度", "info")
        st["bootstrapped"] = True

    def start(self) -> None:
        if is_cloud_mode():
            for ws_id in list_active_workspace_ids():
                try:
                    with workspace_context(ws_id):
                        self._bootstrap_current_workspace()
                except Exception:
                    pass
        else:
            self._bootstrap_current_workspace()
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop())

    async def shutdown(self) -> None:
        self._stop_event.set()
        if self._caffeinate_proc is not None:
            try:
                self._caffeinate_proc.terminate()
            except Exception:
                pass
            self._caffeinate_proc = None
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _run_one_workspace_tick(self) -> bool:
        self._bootstrap_current_workspace()
        self.sync_sleep_prevention()
        is_on = get_setting("autopilot_enabled", "0") == "1"
        if not is_on:
            self.current_stage = "已暂停"
            return False

        st = self._state()
        now_ts = asyncio.get_event_loop().time()
        if now_ts - st["last_imap_poll"] >= 90.0:
            st["last_imap_poll"] = now_ts
            do_deep = not st["did_initial_deep_scan"]
            st["did_initial_deep_scan"] = True
            await self.poll_all_inboxes_once(deep_scan=do_deep)

        did_search = await self._step_search_tasks()
        did_customs_lookup = await self._step_customs_website_lookup()
        did_scrape = await self._step_scrape_one_lead()
        did_ai = await self._step_ai_grade_one_lead()
        did_send = await self._step_dispatch_one_email()

        did_any = any([did_search, did_customs_lookup, did_scrape, did_ai, did_send])
        if not did_any:
            with get_conn() as conn:
                q_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM leads WHERE status = 'queued' AND email != '' AND body_foreign != ''"
                ).fetchone()["c"]
            if q_cnt > 0:
                self.current_stage = f"待发 {q_cnt} 封排期中（等待目标国进入 09:00~19:30 白天或邮箱间隔冷却）"
            else:
                self.current_stage = "后台巡航监控回信与排期中"
        return did_any

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                if is_cloud_mode():
                    ws_list = list_active_workspace_ids()
                    if not ws_list:
                        await asyncio.sleep(4.0)
                        continue
                    any_active = False
                    for ws_id in ws_list:
                        if self._stop_event.is_set():
                            break
                        with workspace_context(ws_id):
                            try:
                                if await self._run_one_workspace_tick():
                                    any_active = True
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                add_log("系统", f"后台循环捕获异常并已自动恢复: {exc}", "warn")
                    await asyncio.sleep(1.5 if any_active else 4.0)
                else:
                    did_any = await self._run_one_workspace_tick()
                    await asyncio.sleep(1.5 if did_any else 4.0)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                add_log("系统", f"后台循环捕获异常并已自动恢复: {exc}", "warn")
                await asyncio.sleep(6.0)

    async def _step_search_tasks(self) -> bool:
        serper_key = get_setting("serper_api_key", "").strip()
        gemini_key = get_setting("gemini_api_key", "").strip()
        if not serper_key:
            return False

        with get_conn() as conn:
            task = row_to_dict(
                conn.execute(
                    "SELECT * FROM search_tasks WHERE status IN ('pending', 'running') ORDER BY id ASC LIMIT 1"
                ).fetchone()
            )
        if not task:
            return False

        product = get_active_product()
        with get_conn() as conn:
            p_row = conn.execute("SELECT * FROM products WHERE id = ?", (task["product_id"],)).fetchone()
            if p_row:
                product = row_to_dict(p_row)
                try:
                    product["target_countries_list"] = json.loads(product.get("target_countries") or "[]")
                except Exception:
                    product["target_countries_list"] = []

        raw_q = json.loads(task.get("queries_json") or "[]")
        regex_limit = _extract_target_limit_from_prompt(task.get("user_prompt", ""))
        if isinstance(raw_q, dict):
            queries = raw_q.get("queries") or []
            target_limit = max(int(raw_q.get("target_lead_limit") or 0), regex_limit)
            refill_round = int(raw_q.get("auto_refill_round") or 0)
        else:
            queries = raw_q
            target_limit = regex_limit
            refill_round = 0

        def _collect_used_queries(cur_queries: list) -> list:
            seen_q: list = []
            for q_it in cur_queries:
                q_s = (q_it.get("query") or "").strip() if isinstance(q_it, dict) else ""
                if q_s and q_s not in seen_q:
                    seen_q.append(q_s)
            with get_conn() as conn:
                hist_rows = conn.execute(
                    "SELECT queries_json FROM search_tasks WHERE product_id = ? AND id != ? AND queries_json != '[]' ORDER BY id DESC LIMIT 12",
                    (task["product_id"], task["id"]),
                ).fetchall()
                for hr in hist_rows:
                    try:
                        parsed_h = json.loads(hr["queries_json"] or "[]")
                        qs = parsed_h.get("queries", []) if isinstance(parsed_h, dict) else parsed_h
                        for q_it in qs:
                            q_s = (q_it.get("query") or "").strip() if isinstance(q_it, dict) else ""
                            if q_s and q_s not in seen_q:
                                seen_q.append(q_s)
                    except Exception:
                        pass
            return seen_q

        if not queries:
            if not gemini_key:
                return False
            self.current_stage = "正在用 AI 生成各国母语搜索词（避开历史已用词）..."
            used_q_list = _collect_used_queries([])
            try:
                q_plan = await generate_localized_search_queries(task["user_prompt"], task["mode"], product, used_queries=used_q_list)
                queries = q_plan.get("queries") or []
                target_limit = max(int(q_plan.get("target_lead_limit") or 0), regex_limit)
            except Exception as exc:
                add_log("拓客搜索", f"生成多语种搜索词失败: {exc}", "warn")
                with get_conn() as conn:
                    conn.execute("UPDATE search_tasks SET status = 'failed' WHERE id = ?", (task["id"],))
                return False

            with get_conn() as conn:
                conn.execute(
                    "UPDATE search_tasks SET queries_json = ?, total_queries = ?, status = 'running' WHERE id = ?",
                    (json.dumps({"target_lead_limit": target_limit, "auto_refill_round": 0, "queries": queries}, ensure_ascii=False), len(queries), task["id"]),
                )
            add_log("拓客搜索", f"已拆解 {len(queries)} 组本土母语搜索词，开始自动搜客", "info")

        idx = int(task.get("completed_queries") or 0)
        qualified_cnt = 0
        pending_digest_cnt = 0
        # 按『最终筛出的带有效邮箱 A/B 级可用买家数』判断是否已达成用户目标家数！
        if target_limit > 0:
            with get_conn() as conn:
                qualified_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND created_at >= ? AND grade IN ('A', 'B')",
                    (task["product_id"], task["created_at"]),
                ).fetchone()["c"]
                pending_digest_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND created_at >= ? AND status IN ('discovered', 'scraped')",
                    (task["product_id"], task["created_at"]),
                ).fetchone()["c"]

            if qualified_cnt >= target_limit:
                cleared_buf = 0
                with get_conn() as conn:
                    conn.execute("UPDATE search_tasks SET status = 'done' WHERE id = ?", (task["id"],))
                    cur_clr = conn.execute(
                        """
                        UPDATE leads
                        SET status = 'filtered', grade = 'C',
                            grade_reason = '本次搜客任务已达目标家数收官，自动释放多余待抓候选缓冲（防止超额发信）'
                        WHERE product_id = ? AND created_at >= ? AND COALESCE(batch_id, 0) = 0
                          AND status IN ('discovered', 'scraped')
                        """,
                        (task["product_id"], task["created_at"]),
                    )
                    cleared_buf = cur_clr.rowcount or 0
                buf_tip = f"（已自动释放 {cleared_buf} 家多余缓冲候选，绝不超额发信）" if cleared_buf else ""
                add_log("目标达成", f"已完成任务目标：实打实筛满 {qualified_cnt}/{target_limit} 家带有效活邮箱的可用买家！{buf_tip}", "success")
                return False

            # 若手头待抓取/待分级的候选网站加上已合格数已够目标值，先把手头网站消化完再决定要不要搜下一条词（省搜索额度）
            if pending_digest_cnt > 0 and (qualified_cnt + pending_digest_cnt) >= target_limit:
                return False

        if idx >= len(queries):
            # 若设了目标家数且尚有缺口，把手头已抓取的消化完后自动接力补词继续搜（最多续 8 轮），绝不半途卡死！
            if target_limit > 0 and qualified_cnt < target_limit:
                if pending_digest_cnt > 0:
                    return False
                if refill_round < 8 and gemini_key:
                    self.current_stage = f"已筛选 {qualified_cnt}/{target_limit} 家，正在自动续写第 {refill_round + 1} 轮全新搜索词补齐缺口..."
                    used_q_list = _collect_used_queries(queries)
                    seen_lower = {x.lower() for x in used_q_list}
                    refill_ok = False
                    refill_hint = (
                        f"上一轮搜词消化完毕，当前实筛 {qualified_cnt}/{target_limit} 家可用买家（还差 {target_limit - qualified_cnt} 家）。"
                        f"这是第 {refill_round + 1} 轮接力补词：请务必换用全新的目标国本土二三线商业城市名、全新细分品类词与批发渠道词；"
                        f"若目标国为非英语国家（如沙特阿拉伯/巴西/墨西哥/德国/波兰等），严禁生成纯英文搜索词，必须 100% 坚持当地母语搜本土真实进口商与批发商！"
                    )
                    try:
                        refill_plan = await generate_localized_search_queries(
                            task["user_prompt"], task["mode"], product, used_queries=used_q_list, refill_context=refill_hint
                        )
                        more_qs = [
                            q_it for q_it in (refill_plan.get("queries") or [])
                            if (q_it.get("query") or "").strip().lower() not in seen_lower
                        ]
                        refill_ok = True
                    except Exception as exc:
                        more_qs = []
                        add_log("接力补词", f"续写新搜索词时暂缓（稍后自动重试）: {exc}", "warn")
                    if more_qs:
                        queries.extend(more_qs)
                        refill_round += 1
                        with get_conn() as conn:
                            conn.execute(
                                "UPDATE search_tasks SET queries_json = ?, total_queries = ?, status = 'running' WHERE id = ?",
                                (
                                    json.dumps(
                                        {"target_lead_limit": target_limit, "auto_refill_round": refill_round, "queries": queries},
                                        ensure_ascii=False,
                                    ),
                                    len(queries),
                                    task["id"],
                                ),
                            )
                        add_log("接力补词", f"当前筛出 {qualified_cnt}/{target_limit} 家可用买家，已自动续写 {len(more_qs)} 组新词（第 {refill_round} 轮接力）补齐剩余缺口", "info")
                        if refill_round >= 3:
                            switch_hint = "建议跑完后换下一个邻国继续拓展" if task.get("mode") == "google_maps" else "建议跑完后切换邻国或改用【Google 地图拓客】"
                            add_log("省钱提醒", f"当前国家已进入第 {refill_round} 轮深挖，头部买家已基本覆盖；若想继续压低单客 API 成本，{switch_hint}", "info")
                        return True
                    if not refill_ok:
                        return False
            with get_conn() as conn:
                conn.execute("UPDATE search_tasks SET status = 'done' WHERE id = ?", (task["id"],))
            if target_limit > 0 and qualified_cnt < target_limit:
                done_hint = (
                    "【Google 地图拓客】已将主要城市实体批发商扫完，建议直接更换下一个邻国继续拓展"
                    if task.get("mode") == "google_maps"
                    else "可换邻国或切换【Google 地图拓客】继续拓展"
                )
                add_log(
                    "拓客完成",
                    f"已完成全部 {refill_round + 1} 轮多角度扩展搜客：在当前搜索条件下实得 {qualified_cnt}/{target_limit} 家有效买家（其余官网无公开邮箱或属同行已过滤），{done_hint}",
                    "info",
                )
            return False

        q_obj = queries[idx]
        self.current_stage = f"正在搜索 {q_obj['country']}: {q_obj['query']}"
        try:
            items = await serper_google_search(
                q_obj["query"],
                api_key=serper_key,
                mode=task["mode"],
                gl=q_obj["gl"],
                hl=q_obj["hl"],
                num=20,
                start_page=1,
            )
            # 若前 2 页搜出来的全是已开发过的老客户域名（去重后剩很少），自动往后深翻到第 3~4 页乃至 5~6 页挖腰部新买家！
            def _count_fresh(cand_items: list) -> int:
                return sum(
                    1 for it in cand_items
                    if it.get("domain") and not is_domain_or_company_duplicate(it["domain"], it.get("company_name", ""), int(task["product_id"]))
                )

            if _count_fresh(items) < 6 and task["mode"] == "google_web":
                for deep_start in (3, 5):
                    deeper = await serper_google_search(
                        q_obj["query"],
                        api_key=serper_key,
                        mode="google_web",
                        gl=q_obj["gl"],
                        hl=q_obj["hl"],
                        num=20,
                        start_page=deep_start,
                    )
                    seen_doms = {x.get("domain") for x in items}
                    for d_it in deeper:
                        if d_it.get("domain") and d_it["domain"] not in seen_doms:
                            items.append(d_it)
                            seen_doms.add(d_it["domain"])
                    if _count_fresh(items) >= 6:
                        break
        except Exception as exc:
            err_s = str(exc)
            add_log("拓客搜索", f"Serper 搜索提示 ({q_obj['query']}): {err_s}", "warn")
            if "401" in err_s or "403" in err_s or "Unauthorized" in err_s:
                with get_conn() as conn:
                    conn.execute("UPDATE search_tasks SET status = 'paused' WHERE id = ?", (task["id"],))
                return False
            # 单条词异常不阻塞整体任务，自动推进至下一组母语搜索词
            with get_conn() as conn:
                conn.execute("UPDATE search_tasks SET completed_queries = ? WHERE id = ?", (idx + 1, task["id"]))
            return True

        added = 0
        skipped_cross = 0
        pinned_task_cfg = extract_pinned_country_from_prompt(task.get("user_prompt", ""))
        effective_country = pinned_task_cfg["country"] if pinned_task_cfg else q_obj["country"]
        effective_lang = pinned_task_cfg["lang"] if pinned_task_cfg else q_obj["language"]

        # 按『真实剩余缺口』动态收窄入库量，避免最后差 5 家却一口气塞进 100 家缓冲导致超标
        if target_limit > 0:
            remaining_need = max(1, target_limit - qualified_cnt - pending_digest_cnt)
            batch_cap = min(22, max(6, remaining_need * 2))
        else:
            batch_cap = 25
        for it in items:
            if added >= batch_cap:
                break
            dom = it.get("domain") or ""
            if not dom or is_domain_or_company_duplicate(dom, it.get("company_name", ""), int(task["product_id"])):
                continue
            # 0-Token 拦截异国专属国别后缀（如沙特任务直接过滤 .in 印度 / .ae 阿联酋 / .tr 土耳其 / .cn 中国）
            if effective_country and is_conflicting_country_cctld(dom, effective_country):
                skipped_cross += 1
                continue
            # 0-Token 拦截中/印/土等国出口工厂的跨国英文 SEO 软文页
            if is_exporter_seo_article_or_competitor(it.get("website", ""), it.get("company_name", ""), it.get("snippet", "")):
                skipped_cross += 1
                continue
            with get_conn() as conn:
                conn.execute(
                    """
                    INSERT INTO leads (
                        product_id, company_name, domain, website, country, language,
                        source, raw_snippet, phone_whatsapp, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', ?)
                    """,
                    (
                        task["product_id"],
                        it["company_name"],
                        dom,
                        it["website"],
                        effective_country,
                        effective_lang,
                        it["source"],
                        it.get("snippet", ""),
                        it.get("phone", ""),
                        now_str(),
                    ),
                )
            added += 1

        new_done = idx + 1
        new_status = "done" if (new_done >= len(queries) and target_limit == 0) else "running"
        with get_conn() as conn:
            conn.execute(
                "UPDATE search_tasks SET completed_queries = ?, found_count = found_count + ?, status = ? WHERE id = ?",
                (new_done, added, new_status, task["id"]),
            )
        cross_note = f"（已秒滤 {skipped_cross} 家异国/出口同行SEO页）" if skipped_cross else ""
        add_log("拓客搜索", f"[{effective_country}] 搜索词「{q_obj['query']}」新增入库 {added} 家去重后潜在网站{cross_note}", "info")
        return True

    async def _step_customs_website_lookup(self) -> bool:
        serper_key = get_setting("serper_api_key", "").strip()
        if not serper_key:
            return False

        with get_conn() as conn:
            lead = row_to_dict(
                conn.execute(
                    "SELECT * FROM leads WHERE status = 'customs_need_web' ORDER BY id ASC LIMIT 1"
                ).fetchone()
            )
        if not lead:
            return False

        self.current_stage = f"海关数据核验：正在联网查找 {lead['company_name']} 官网..."
        prof = COUNTRY_PROFILES.get(lead.get("country") or "", {})
        gl = prof.get("gl", "us")
        try:
            found = await lookup_website_for_customs_company(
                lead["company_name"], lead.get("country") or "", api_key=serper_key, gl=gl
            )
        except Exception as exc:
            add_log("海关拓客", f"查找海关买家官网异常: {exc}", "warn")
            return False

        batch_id = int(lead.get("batch_id") or 0)
        if not found or not found.get("domain"):
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = '联网未查到现存官方网站（疑似停业或无独立站）' WHERE id = ?",
                    (lead["id"],),
                )
                if batch_id > 0:
                    conn.execute(
                        "UPDATE customs_batches SET processed_count = processed_count + 1, filtered_invalid = filtered_invalid + 1 WHERE id = ?",
                        (batch_id,),
                    )
            return True

        dom = found["domain"]
        # 检查是否与历史已联系域名撞车
        with get_conn() as conn:
            dup = conn.execute(
                "SELECT id FROM leads WHERE lower(domain) = ? AND id != ? LIMIT 1",
                (dom.lower(), lead["id"]),
            ).fetchone()
            if dup:
                conn.execute(
                    "UPDATE leads SET domain = ?, website = ?, status = 'filtered', grade = 'C', grade_reason = '与历史客户库域名重复，自动防撞车跳过' WHERE id = ?",
                    (dom, found["website"], lead["id"]),
                )
                if batch_id > 0:
                    conn.execute(
                        "UPDATE customs_batches SET processed_count = processed_count + 1, filtered_invalid = filtered_invalid + 1 WHERE id = ?",
                        (batch_id,),
                    )
                return True

            conn.execute(
                "UPDATE leads SET domain = ?, website = ?, raw_snippet = ?, status = 'discovered' WHERE id = ?",
                (
                    dom,
                    found["website"],
                    (lead.get("raw_snippet", "") + " | " + found.get("snippet", "")).strip(" |"),
                    lead["id"],
                ),
            )
        return True

    async def _step_scrape_one_lead(self) -> bool:
        with get_conn() as conn:
            lead = row_to_dict(
                conn.execute(
                    "SELECT * FROM leads WHERE status = 'discovered' ORDER BY id ASC LIMIT 1"
                ).fetchone()
            )
        if not lead:
            return False

        self.current_stage = f"正在抓取客户官网与穿透联系页: {lead['domain']}"
        product = get_active_product()
        batch_id = int(lead.get("batch_id") or 0)

        if is_blocked_platform(lead.get("website") or lead.get("domain") or ""):
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = '第三方平台或黄页目录站，自动跳过' WHERE id = ?",
                    (lead["id"],),
                )
            return True

        other_cctld_country = is_conflicting_country_cctld(
            lead.get("website") or lead.get("domain") or "", lead.get("country") or ""
        )
        if other_cctld_country:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                    (f"域名归属{other_cctld_country}，非本次目标国（{lead.get('country')}）本土企业，0 Token 跳过", lead["id"]),
                )
            return True

        seo_hit = is_exporter_seo_article_or_competitor(
            lead.get("website") or "", lead.get("company_name") or "", lead.get("raw_snippet") or ""
        )
        if seo_hit:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                    (f"硬过滤拦截（{seo_hit}），0 Token 直接淘汰", lead["id"]),
                )
            return True

        info = await scrape_company_website(lead.get("website") or lead.get("domain"))
        if not info.get("reachable"):
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                    (f"官网无法访问或已失效 ({info.get('error', '')[:60]})", lead["id"]),
                )
                if batch_id > 0:
                    conn.execute(
                        "UPDATE customs_batches SET processed_count = processed_count + 1, filtered_invalid = filtered_invalid + 1 WHERE id = ?",
                        (batch_id,),
                    )
            return True

        combined_signal_text = f"{lead.get('company_name', '')} {lead.get('raw_snippet', '')} {info.get('summary_text', '')}"
        comp_hit = check_chinese_competitor_signals(
            combined_signal_text,
            product.get("exclude_keywords", ""),
            phone_whatsapp=info.get("phone_whatsapp") or lead.get("phone_whatsapp") or "",
        )
        if comp_hit:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                    (f"硬过滤拦截（{comp_hit}），0 Token 消耗直接淘汰", lead["id"]),
                )
                if batch_id > 0:
                    conn.execute(
                        "UPDATE customs_batches SET processed_count = processed_count + 1, filtered_invalid = filtered_invalid + 1 WHERE id = ?",
                        (batch_id,),
                    )
            add_log("硬过滤", f"拦截疑似同行/排除特征网站 {lead['domain']} ({comp_hit})", "info")
            return True

        # 两段式省钱漏斗·第1关（宽进极简初筛）：在烧 Serper 全网深挖邮箱和 3000 字长写信 Prompt 之前，极低成本挡掉 100% 铁废站！
        gemini_key = get_setting("gemini_api_key", "").strip()
        if batch_id == 0 and gemini_key:
            self.current_stage = f"极简初筛判断是否对口: {lead['domain']}"
            pre = await quick_prescreen_lead(lead, product, info.get("summary_text", ""))
            if not pre.get("pass", True):
                pre_country = pre.get("country") or (lead.get("country") or "")
                pre_reason = f"【轻筛省额拦截】{pre.get('reason') or '行业或国别明显不符'}（已省去深挖邮箱与写信大Prompt费用）"
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE leads SET country = COALESCE(NULLIF(?, ''), country), site_summary = ?, status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                        (pre_country, info.get("summary_text", ""), pre_reason, lead["id"]),
                    )
                add_log("轻筛省额", f"淘汰无关站点 {lead['domain']} ({pre_country or '未识别'})：{pre.get('reason', '')}", "info")
                return True

        best_email = info.get("best_email") or lead.get("email") or ""
        best_role = info.get("best_role", "general")
        all_emails_list = list(info.get("all_emails") or [])

        # 全网猎头补刀：仅对已通过初筛的对口潜力买家，在官网未找到邮箱或未找到一手『采购/进口/老板 (buyer)』邮箱时，再去 Google 补搜一次！
        serper_key = get_setting("serper_api_key", "").strip()
        if (not best_email or best_role != "buyer") and serper_key and lead.get("domain"):
            prof = COUNTRY_PROFILES.get(lead.get("country") or "", {})
            self.current_stage = f"全网深挖采购邮箱: @{lead['domain']}"
            hunted = await deep_hunt_emails_via_google(lead["domain"], api_key=serper_key, gl=prof.get("gl", "us"))
            if hunted:
                merged_raw = [x["email"] for x in hunted] + all_emails_list + ([best_email] if best_email else [])
                reranked = clean_and_rank_emails(merged_raw, lead["domain"])
                if reranked:
                    old_role = best_role
                    best_email = reranked[0]["email"]
                    best_role = reranked[0]["role"]
                    all_emails_list = [x["email"] for x in reranked[:6]]
                    if best_role == "buyer" and old_role != "buyer":
                        add_log("深挖成功", f"全网补刀为 {lead['company_name']} 挖出一手采购/决策人邮箱: {best_email}", "success")

        if not best_email:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET site_summary = ?, phone_whatsapp = COALESCE(NULLIF(?, ''), phone_whatsapp), status = 'filtered', grade = 'C', grade_reason = '官网及全网反查均未找到有效存活邮箱' WHERE id = ?",
                    (info.get("summary_text", ""), info.get("phone_whatsapp", ""), lead["id"]),
                )
                if batch_id > 0:
                    conn.execute(
                        "UPDATE customs_batches SET processed_count = processed_count + 1, filtered_invalid = filtered_invalid + 1 WHERE id = ?",
                        (batch_id,),
                    )
            return True

        # 同集团企业邮箱后缀防重检查（避免同一家母公司的多个商城子域名重复发信）
        dup_mail_reason = is_corporate_email_duplicate(best_email, int(lead["product_id"]), int(lead["id"]))
        if dup_mail_reason:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET email = ?, status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                    (best_email, dup_mail_reason, lead["id"]),
                )
                if batch_id > 0:
                    conn.execute(
                        "UPDATE customs_batches SET processed_count = processed_count + 1, filtered_invalid = filtered_invalid + 1 WHERE id = ?",
                        (batch_id,),
                    )
            add_log("同集团去重", dup_mail_reason, "info")
            return True

        with get_conn() as conn:
            conn.execute(
                """
                UPDATE leads SET
                    site_summary = ?,
                    email = ?,
                    email_role = ?,
                    all_emails = ?,
                    mx_valid = 1,
                    phone_whatsapp = COALESCE(NULLIF(?, ''), phone_whatsapp),
                    contact_person = ?,
                    status = 'scraped'
                WHERE id = ?
                """,
                (
                    info.get("summary_text", ""),
                    best_email,
                    best_role,
                    json.dumps(all_emails_list or [best_email], ensure_ascii=False),
                    info.get("phone_whatsapp", ""),
                    info.get("contact_person", ""),
                    lead["id"],
                ),
            )
            if batch_id > 0:
                conn.execute(
                    "UPDATE customs_batches SET valid_email_count = valid_email_count + 1 WHERE id = ?",
                    (batch_id,),
                )
        return True

    def _enforce_latest_task_cap_if_reached(self, product_id: int) -> bool:
        """
        检查当前产品线最新一条设了目标家数（如 65 家）的非海关搜客任务是否已满额。
        若已达到 target_limit，立即结束任务并清理该任务之后多余的 discovered/scraped 缓冲，杜绝要 65 家跑出 96 家！
        """
        cleared_cnt = 0
        reached_info = None
        with get_conn() as conn:
            t_row = conn.execute(
                "SELECT id, user_prompt, queries_json, status, created_at FROM search_tasks WHERE product_id = ? ORDER BY id DESC LIMIT 1",
                (product_id,),
            ).fetchone()
            if not t_row:
                return False
            try:
                raw_q = json.loads(t_row["queries_json"] or "[]")
            except Exception:
                raw_q = []
            t_lim = max(
                int(raw_q.get("target_lead_limit") or 0) if isinstance(raw_q, dict) else 0,
                _extract_target_limit_from_prompt(t_row["user_prompt"] or ""),
            )
            if t_lim <= 0:
                return False
            q_cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND created_at >= ? AND COALESCE(batch_id, 0) = 0 AND grade IN ('A', 'B')",
                (product_id, t_row["created_at"]),
            ).fetchone()["c"]
            if q_cnt >= t_lim:
                if t_row["status"] in ("pending", "running"):
                    conn.execute("UPDATE search_tasks SET status = 'done' WHERE id = ?", (t_row["id"],))
                cur_clr = conn.execute(
                    """
                    UPDATE leads
                    SET status = 'filtered', grade = 'C',
                        grade_reason = '本次搜客任务已达目标家数收官，自动释放多余待抓候选缓冲（防止超额发信）'
                    WHERE product_id = ? AND created_at >= ? AND COALESCE(batch_id, 0) = 0
                      AND status IN ('discovered', 'scraped')
                    """,
                    (product_id, t_row["created_at"]),
                )
                cleared_cnt = cur_clr.rowcount or 0
                if cleared_cnt > 0 or t_row["status"] in ("pending", "running"):
                    reached_info = (q_cnt, t_lim, cleared_cnt)
        if reached_info:
            qc, tl, cc = reached_info
            add_log("目标封顶", f"任务已精准筛满 {qc}/{tl} 家可用买家，已立即停止继续评级并释放 {cc} 家富余缓冲网站", "success")
            return True
        return False

    async def _step_ai_grade_one_lead(self) -> bool:
        if not get_setting("gemini_api_key", "").strip():
            return False

        with get_conn() as conn:
            lead = row_to_dict(
                conn.execute(
                    "SELECT * FROM leads WHERE status = 'scraped' ORDER BY id ASC LIMIT 1"
                ).fetchone()
            )
        if not lead:
            return False

        # 若该线索属于普通搜客任务（非海关导入），先检查任务是否已经满额（例如已满 65 家），满额立即收官停跑！
        if int(lead.get("batch_id") or 0) == 0 and self._enforce_latest_task_cap_if_reached(int(lead["product_id"])):
            return True

        product = get_active_product()
        with get_conn() as conn:
            p_row = conn.execute("SELECT * FROM products WHERE id = ?", (lead["product_id"],)).fetchone()
            if p_row:
                product = row_to_dict(p_row)

        self.current_stage = f"AI 正在评估分级并撰写母语信: {lead['company_name']}"
        try:
            ai_res = await evaluate_and_write_outreach(lead, product)
        except Exception as exc:
            add_log("AI分级", f"评估客户 {lead['domain']} 时暂缓: {exc}", "warn")
            await asyncio.sleep(5.0)
            return False

        grade = str(ai_res.get("grade") or "C").upper().strip()
        if grade not in ("A", "B", "C"):
            grade = "C"

        raw_score = int(ai_res.get("score") or 0)
        reason_txt = (ai_res.get("grade_reason") or "").strip()

        expected_country = (lead.get("country") or "").strip()
        prof_exp = get_country_profile(expected_country)
        expected_lang = (lead.get("language") or prof_exp.get("lang") or "").strip()
        ai_country = (ai_res.get("country") or "").strip()

        # 硬核跨国跑偏拦截：若线索已有明确目标国（如沙特阿拉伯），但背调发现实际为中国/印度/土耳其/阿联酋/美国公司，直接一票否决淘汰！
        if grade in ("A", "B") and expected_country and ai_country and not is_country_matching_target(ai_country, expected_country):
            grade = "C"
            raw_score = min(raw_score, 20)
            reason_txt = f"【跨国自动拦截】识别企业位于 {ai_country}，非指令目标国（{expected_country}）本土买家 · {reason_txt}"

        # 语言质量安全拦截：允许按客户官网实际语言使用「当地母语」或「英语」，但严禁误发中文正文或声明语种与正文严重不符
        if grade in ("A", "B") and not verify_outreach_language_match(
            expected_lang, ai_res.get("body_foreign") or "", ai_res.get("language") or "", allow_english=True
        ):
            grade = "C"
            raw_score = min(raw_score, 30)
            reason_txt = f"【语言核验拦截】生成正文语言异常（疑似中文或语种不匹配），已拦停防错发 · {reason_txt}"

        # 硬核定级锁：没有一手精准采购/进口/老板直属邮箱 (email_role != 'buyer')，最高严格封顶 B 级！
        if grade == "A" and lead.get("email_role") != "buyer":
            grade = "B"
            raw_score = min(raw_score, 78)
            reason_txt = f"【对口买家·因仅获客服/销售邮箱封顶B级求引荐】{reason_txt}"

        # B级求引荐客户在 A级发完后也可支持递补发信（默认开启递补排队，发信引擎严格优先发 A 级！）
        auto_b = get_setting("auto_send_b_grade", "1") == "1"
        if grade == "A" or (grade == "B" and auto_b):
            next_status = "queued"
        elif grade == "B":
            next_status = "standby_b"
        else:
            next_status = "filtered"

        batch_id = int(lead.get("batch_id") or 0)
        country_cn = ai_country or expected_country or ""
        # 如实记录 AI 根据该客户官网/联系人实际选用的写信语言（如 英语 或 阿拉伯语/波兰语），确保后续回信与翻译 100% 对应！
        lang_name = (ai_res.get("language") or "").strip() or expected_lang or (lead.get("language") or "")
        angle = ai_res.get("outreach_angle") or ("referral_ask" if lead.get("email_role") != "buyer" else "direct_pitch")
        save_subj = "" if grade == "C" else (ai_res.get("subject") or "")
        save_body = "" if grade == "C" else (ai_res.get("body_foreign") or "")
        save_subj_cn = "" if grade == "C" else (ai_res.get("subject_cn") or "")
        save_body_cn = "" if grade == "C" else (ai_res.get("body_cn") or "")
        save_fu = "" if grade == "C" else (ai_res.get("followup_body_foreign") or "")
        save_fu_cn = "" if grade == "C" else (ai_res.get("followup_body_cn") or "")

        with get_conn() as conn:
            conn.execute(
                """
                UPDATE leads SET
                    country = ?,
                    language = ?,
                    grade = ?,
                    score = ?,
                    grade_reason = ?,
                    outreach_angle = ?,
                    subject = ?,
                    body_foreign = ?,
                    subject_cn = ?,
                    body_cn = ?,
                    followup_body_foreign = ?,
                    followup_body_cn = ?,
                    status = ?
                WHERE id = ?
                """,
                (
                    country_cn,
                    lang_name,
                    grade,
                    raw_score,
                    reason_txt,
                    angle,
                    save_subj,
                    save_body,
                    save_subj_cn,
                    save_body_cn,
                    save_fu,
                    save_fu_cn,
                    next_status,
                    lead["id"],
                ),
            )
            if batch_id > 0:
                conn.execute(
                    "UPDATE customs_batches SET processed_count = processed_count + 1, grade_a_count = grade_a_count + ? WHERE id = ?",
                    (1 if grade == "A" else 0, batch_id),
                )
                # 检查该批次海关数据是否已全部处理完
                b_row = conn.execute(
                    "SELECT COUNT(*) AS rem FROM leads WHERE batch_id = ? AND status IN ('customs_need_web', 'discovered', 'scraped')",
                    (batch_id,),
                ).fetchone()
                if b_row and b_row["rem"] == 0:
                    conn.execute("UPDATE customs_batches SET status = 'done' WHERE id = ?", (batch_id,))

        if grade == "C":
            add_log(
                "AI分级",
                f"淘汰 {lead['company_name']} ({country_cn or '未识别'}) → 【C级·已过滤不发信】{reason_txt[:65]}",
                "info",
            )
        else:
            angle_cn = "求引荐话术" if angle == "referral_ask" else "主力开发信"
            add_log(
                "AI分级",
                f"完成 {lead['company_name']} ({country_cn}) 背调 → 【{grade}级】{reason_txt[:45]}（已生成{lang_name}{angle_cn}）",
                "success" if grade == "A" else "info",
            )
            if batch_id == 0:
                self._enforce_latest_task_cap_if_reached(int(lead["product_id"]))
        return True

    async def _step_dispatch_one_email(self) -> bool:
        now_dt = datetime.now()
        now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        # 先检查是否有到期需要发第 2 封自动跟进的老客户（受『每日自动跟进占比上限』保护，绝不挤占新客拓客主额度；A级与高分买家优先！）
        try:
            fu_ratio = max(0, min(100, int(get_setting("followup_daily_ratio", "30") or "30")))
        except Exception:
            fu_ratio = 30
        try:
            fu_min_score = max(0, int(get_setting("followup_min_score", "0") or "0"))
        except Exception:
            fu_min_score = 0

        follow_candidates = []
        if fu_ratio > 0:
            today_s = now_dt.strftime("%Y-%m-%d")
            with get_conn() as conn:
                cap_row = conn.execute(
                    "SELECT COALESCE(SUM(daily_limit), 0) AS total_cap FROM mail_accounts WHERE enabled = 1"
                ).fetchone()
                total_daily_cap = int(cap_row["total_cap"] or 0) if cap_row else 0
                fu_sent_today = conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM messages
                    WHERE direction = 'outbound'
                      AND substr(created_at, 1, 10) = ?
                      AND (intent = 'followup' OR (lower(subject) LIKE 're:%' AND lead_id IN (SELECT id FROM leads WHERE status = 'sent_2')))
                    """,
                    (today_s,),
                ).fetchone()["c"]
                has_queued_new = (
                    conn.execute(
                        "SELECT 1 FROM leads WHERE status = 'queued' AND email != '' AND body_foreign != '' LIMIT 1"
                    ).fetchone()
                    is not None
                )
                max_fu_today = max(1, round(total_daily_cap * fu_ratio / 100.0)) if total_daily_cap > 0 else 0
                allow_followup = (fu_sent_today < max_fu_today) or (not has_queued_new)

                if allow_followup:
                    fu_sql = """
                        SELECT * FROM leads
                        WHERE status = 'sent_1'
                          AND replied_at = ''
                          AND next_action_at != ''
                          AND next_action_at <= ?
                          AND followup_body_foreign != ''
                    """
                    fu_params: list = [now_s]
                    if fu_min_score >= 900:
                        fu_sql += " AND grade = 'A'"
                    elif fu_min_score > 0:
                        fu_sql += " AND (grade = 'A' OR score >= ?)"
                        fu_params.append(fu_min_score)
                    fu_sql += " ORDER BY CASE WHEN grade = 'A' THEN 0 ELSE 1 END, score DESC, next_action_at ASC LIMIT 12"
                    follow_candidates = rows_to_list(conn.execute(fu_sql, tuple(fu_params)).fetchall())

        for fc in follow_candidates:
            if not is_customer_daytime(fc.get("country", "")):
                continue
            acc = pick_available_account(locked_account_id=int(fc.get("assigned_account_id") or 0))
            if not acc:
                continue
            subj = fc["subject"] if fc["subject"].lower().startswith("re:") else f"Re: {fc['subject']}"
            try:
                msg_id = await send_email_via_account(
                    acc,
                    to_email=fc["email"],
                    subject=subj,
                    body_text=fc["followup_body_foreign"],
                    in_reply_to=fc.get("first_message_id") or "",
                )
                rendered_fu_foreign = render_account_placeholders(fc["followup_body_foreign"], acc)
                rendered_fu_cn = render_account_placeholders(fc.get("followup_body_cn", ""), acc)
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE leads SET status = 'sent_2', followup_count = followup_count + 1, followup_body_foreign = ?, followup_body_cn = ?, last_sent_at = ?, next_action_at = '' WHERE id = ?",
                        (rendered_fu_foreign, rendered_fu_cn, now_str(), fc["id"]),
                    )
                    conn.execute(
                        """
                        INSERT INTO messages (lead_id, account_id, direction, sender, recipient, subject, body_original, body_cn, intent, message_id_header, created_at)
                        VALUES (?, ?, 'outbound', ?, ?, ?, ?, ?, 'followup', ?, ?)
                        """,
                        (
                            fc["id"], acc["id"], acc["email"], fc["email"],
                            subj, rendered_fu_foreign, rendered_fu_cn, msg_id, now_str(),
                        ),
                    )
                add_log("自动跟进", f"使用原账号 {acc['email']} 向 {fc['company_name']} ({fc.get('grade', 'B')}级·{fc.get('score', 0)}分) 发送了第 2 封母语跟进信", "info")
                return True
            except Exception as exc:
                cool_s = mark_account_temporary_error(acc["id"], str(exc))
                add_log("发信异常", f"跟进邮件发送失败 ({acc['email']}，已避让 {cool_s // 60} 分钟): {exc}", "warn")
                return False

        # 再检查排队待发第 1 封开发信的新客户（永远严格优先发 A 级真采购客户，A 级发空后才递补发 B 级求引荐！）
        active_target_country = get_setting("active_target_country", "").strip()
        with get_conn() as conn:
            if not active_target_country:
                run_task = conn.execute(
                    "SELECT user_prompt FROM search_tasks WHERE status IN ('pending', 'running') ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if run_task:
                    pin_run = extract_pinned_country_from_prompt(run_task["user_prompt"] or "")
                    if pin_run:
                        active_target_country = pin_run["country"]
            queued_leads = rows_to_list(
                conn.execute(
                    "SELECT * FROM leads WHERE status = 'queued' AND email != '' AND body_foreign != '' ORDER BY CASE WHEN grade = 'A' THEN 0 ELSE 1 END, score DESC, id ASC LIMIT 80"
                ).fetchall()
            )

        if not queued_leads:
            return False

        target_lead = None
        acc = None
        for ql in queued_leads:
            # 发信前终极防误发守卫：拦截假占位邮箱(如name@company.com)/中国同行/明显跨国残余/沙特任务却混入英文正文的历史待发脏记录
            ql_email = (ql.get("email") or "").strip().lower()
            ql_dom = (ql.get("domain") or "").strip().lower()
            ql_country = (ql.get("country") or "").strip()
            guard_reason = ""
            inv_mail_reason = get_invalid_email_reason(ql_email)
            off_dom_reason = is_official_or_government_domain(ql_dom) if ql_dom else None
            if inv_mail_reason:
                guard_reason = f"法务/隐私/官方或无效邮箱硬拦截（{ql_email}：{inv_mail_reason}）"
            elif off_dom_reason:
                guard_reason = f"官方政府/司法/机构网站硬拦截（{off_dom_reason}）"
            elif ql_country == "中国" or ql_dom.endswith(".cn") or ql_email.endswith(".cn"):
                guard_reason = "检测到中国本土企业/域名，发信前硬拦截"
            elif ql_country and is_conflicting_country_cctld(ql_dom or ql_email.split("@")[-1], ql_country):
                guard_reason = f"域名后缀与目标国家（{ql_country}）冲突，发信前硬拦截"
            elif not verify_outreach_language_match(
                ql.get("language") or "", ql.get("body_foreign") or "", ql.get("language") or "", allow_english=True
            ):
                guard_reason = "开发信正文语言异常（疑似中文或与标定语种不符），已拦停防误发"
            if guard_reason:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                        (guard_reason, ql["id"]),
                    )
                add_log("发信拦截", f"拦截异常待发客户 {ql['company_name']}：{guard_reason}", "warn")
                continue

            # 单国任务发信硬隔离：当前锁定发【active_target_country】时，自动跳过并暂缓其他国家（如历史遗留的巴西）待发客户，防止与同事撞客！
            if active_target_country and ql_country and not is_country_matching_target(ql_country, active_target_country):
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE leads SET status = 'standby_b' WHERE id = ? AND status = 'queued'",
                        (ql["id"],),
                    )
                add_log(
                    "国家隔离",
                    f"当前锁定开发【{active_target_country}】，已自动暂缓非目标国待发客户 {ql['company_name']} ({ql_country})，杜绝跨国混发与撞客",
                    "info",
                )
                continue

            dup_reason = check_already_contacted_before_send(
                int(ql["id"]), ql.get("email", ""), ql.get("domain", ""), int(ql.get("product_id") or 0)
            )
            if dup_reason:
                with get_conn() as conn:
                    conn.execute(
                        "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                        (f"发信前防重硬闸拦截：{dup_reason}", ql["id"]),
                    )
                add_log("防重熔断", f"拦截重复客户 {ql['company_name']}：{dup_reason}", "warn")
                continue
            if not is_customer_daytime(ql.get("country", "")):
                continue
            cand_acc = pick_available_account(locked_account_id=0, product_id=int(ql.get("product_id") or 0))
            if cand_acc:
                target_lead = ql
                acc = cand_acc
                break
        if not target_lead or not acc:
            return False

        product = get_active_product()
        followup_days = int(product.get("followup_days") or 5)
        next_follow_str = (datetime.now() + timedelta(days=followup_days)).strftime("%Y-%m-%d %H:%M:%S")

        send_subject = sanitize_cold_subject(target_lead["subject"])
        send_subject_cn = sanitize_cold_subject(target_lead.get("subject_cn", ""))
        self.current_stage = f"正在通过 {acc['email']} 向 {target_lead['company_name']} 发送开发信..."
        try:
            msg_id = await send_email_via_account(
                acc,
                to_email=target_lead["email"],
                subject=send_subject,
                body_text=target_lead["body_foreign"],
            )
            rendered_sent = render_account_placeholders(target_lead["body_foreign"], acc)
            rendered_cn = render_account_placeholders(target_lead.get("body_cn", ""), acc)
            with get_conn() as conn:
                conn.execute(
                    """
                    UPDATE leads SET
                        status = 'sent_1',
                        assigned_account_id = ?,
                        subject = ?,
                        subject_cn = ?,
                        body_foreign = ?,
                        body_cn = ?,
                        first_message_id = ?,
                        last_sent_at = ?,
                        next_action_at = ?
                    WHERE id = ?
                    """,
                    (acc["id"], send_subject, send_subject_cn, rendered_sent, rendered_cn, msg_id, now_str(), next_follow_str, target_lead["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO messages (lead_id, account_id, direction, sender, recipient, subject, body_original, body_cn, message_id_header, created_at)
                    VALUES (?, ?, 'outbound', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_lead["id"], acc["id"], acc["email"], target_lead["email"],
                        send_subject, rendered_sent, rendered_cn, msg_id, now_str(),
                    ),
                )
            add_log(
                "错峰发信",
                f"[{acc['email']}] 已向 {target_lead['country']} 客户 {target_lead['company_name']} ({target_lead['email']}) 投递第 1 封开发信",
                "success",
            )
            return True
        except Exception as exc:
            cool_s = mark_account_temporary_error(acc["id"], str(exc))
            with get_conn() as conn:
                conn.execute("UPDATE mail_accounts SET status_note = ? WHERE id = ?", (f"暂避中: {str(exc)[:36]}", acc["id"]))
            add_log("发信异常", f"账号 {acc['email']} 发送失败，已自动避让 {cool_s // 60} 分钟交由其他正常邮箱接力: {exc}", "warn")
            return False

    async def poll_all_inboxes_once(self, deep_scan: bool = False) -> int:
        """轮询所有启用邮箱的收件箱，识别阿里邮箱/全平台系统退信及客户回信，一旦匹配回信立即熔断后续跟进并推送通知"""
        with get_conn() as conn:
            accounts = rows_to_list(conn.execute("SELECT * FROM mail_accounts WHERE enabled = 1").fetchall())
        if not accounts:
            self.last_poll_bounces = 0
            return 0

        new_replies = 0
        new_bounces = 0
        product = get_active_product()

        for acc in accounts:
            try:
                inbox_items = await fetch_recent_inbox_messages(acc, deep_scan=deep_scan)
            except Exception:
                continue

            for item in inbox_items:
                msg_id_hdr = (item.get("message_id") or "").strip()
                from_em = item.get("from_email") or ""
                from_dom = item.get("from_domain") or ""
                subj_txt = (item.get("subject") or "").strip()
                body_txt = (item.get("body") or "").strip()
                is_auto_ack = bool(item.get("is_auto_ack"))
                if not from_em:
                    continue

                pending_logs: list = []
                lead_row = None
                is_bounce_mail = False
                already_seen = False
                with get_conn() as conn:
                    if msg_id_hdr:
                        exists = conn.execute(
                            "SELECT id FROM messages WHERE message_id_header = ? LIMIT 1", (msg_id_hdr,)
                        ).fetchone()
                        if exists:
                            already_seen = True

                    if not already_seen:
                        # 自动识别全平台系统退信通知（含阿里邮箱 no-reply@mailsupport.aliyun.com 中文退信、Mailer-Daemon、Postmaster 等）并剔除无效死信客户！
                        flag_bounce = bool(item.get("is_bounce")) or (
                            any(b_tok in from_em for b_tok in ("mailer-daemon@", "postmaster@", "mailsupport.aliyun.com"))
                            or any(st in subj_txt.lower() for st in ("delivery status notification", "系统退信", "退信通知", "undelivered mail", "mail delivery failed"))
                        )
                        if flag_bounce:
                            is_bounce_mail = True
                            bounce_reason = (item.get("bounce_reason") or "收件方邮箱地址不存在或不可用").strip()
                            bounced_addrs = list(item.get("bounced_emails") or [])
                            if not bounced_addrs:
                                import re as _re
                                bounced_addrs = list(set(_re.findall(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15}", body_txt)))
                            seen_lead_ids = set()
                            for b_addr in bounced_addrs:
                                b_low = (b_addr or "").strip().lower()
                                if not b_low or b_low == acc["email"].lower() or "mailsupport.aliyun.com" in b_low:
                                    continue
                                b_lead = conn.execute("SELECT id, company_name FROM leads WHERE lower(email) = ? ORDER BY id DESC LIMIT 1", (b_low,)).fetchone()
                                if not b_lead:
                                    m_ref = conn.execute(
                                        "SELECT lead_id FROM messages WHERE direction = 'outbound' AND lower(recipient) LIKE ? ORDER BY id DESC LIMIT 1",
                                        (f"%{b_low}%",),
                                    ).fetchone()
                                    if m_ref:
                                        b_lead = conn.execute("SELECT id, company_name FROM leads WHERE id = ? LIMIT 1", (m_ref["lead_id"],)).fetchone()
                                if b_lead and int(b_lead["id"]) not in seen_lead_ids:
                                    seen_lead_ids.add(int(b_lead["id"]))
                                    already_bounced = conn.execute(
                                        "SELECT id FROM messages WHERE lead_id = ? AND intent = 'bounce' LIMIT 1",
                                        (b_lead["id"],),
                                    ).fetchone()
                                    conn.execute(
                                        """
                                        UPDATE leads SET
                                            status = 'filtered',
                                            grade = 'C',
                                            next_action_at = '',
                                            assigned_account_id = CASE WHEN COALESCE(assigned_account_id, 0) = 0 THEN ? ELSE assigned_account_id END,
                                            grade_reason = ?
                                        WHERE id = ?
                                        """,
                                        (acc["id"], f"发信后收到系统退信（{bounce_reason}），已自动剔除停发", b_lead["id"]),
                                    )
                                    if not already_bounced:
                                        conn.execute(
                                            "INSERT INTO messages (lead_id, account_id, direction, sender, recipient, subject, body_original, body_cn, intent, message_id_header, created_at) VALUES (?, ?, 'inbound', ?, ?, ?, ?, ?, 'bounce', ?, ?)",
                                            (
                                                b_lead["id"], acc["id"], from_em, acc["email"], subj_txt,
                                                body_txt[:1500] or "bounce", f"系统退信：{bounce_reason}",
                                                msg_id_hdr or f"bounce-{b_lead['id']}-{b_low}", now_str(),
                                            ),
                                        )
                                        new_bounces += 1
                                        pending_logs.append(("退信拦截", f"[{acc['email']}] 检测到 {b_low} ({b_lead['company_name']}) 系统退信（{bounce_reason}），已自动标记失效并永久停发", "warn"))

                        if not is_bounce_mail:
                            # 双重匹配：精确邮箱匹配 或 同公司根域名匹配（完美捕获销售同事转发给采购后由新邮箱回信的场景！）
                            lead_row = conn.execute(
                                "SELECT * FROM leads WHERE lower(email) = ? ORDER BY id DESC LIMIT 1", (from_em,)
                            ).fetchone()
                            if not lead_row and from_dom and from_dom not in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com"):
                                lead_row = conn.execute(
                                    "SELECT * FROM leads WHERE lower(domain) = ? AND status IN ('sent_1', 'sent_2', 'replied') ORDER BY id DESC LIMIT 1",
                                    (from_dom,),
                                ).fetchone()
                            # 二重内容防重：即使外部邮件无 Message-ID 或经转发改头，只要同一客户+发件人+标题+正文前160字已入库，绝不重复触发！
                            if lead_row:
                                dup_msg = conn.execute(
                                    """
                                    SELECT id FROM messages
                                    WHERE lead_id = ? AND direction = 'inbound' AND lower(sender) = ?
                                      AND subject = ? AND substr(body_original, 1, 160) = ?
                                    LIMIT 1
                                    """,
                                    (lead_row["id"], from_em.lower(), subj_txt, body_txt[:160]),
                                ).fetchone()
                                if dup_msg:
                                    already_seen = True

                for tag_s, msg_s, lvl_s in pending_logs:
                    add_log(tag_s, msg_s, lvl_s)
                if already_seen or is_bounce_mail or not lead_row:
                    continue

                lead = row_to_dict(lead_row)

                # 系统自动送达回执 / noreply 工单确认邮件：静默归档防重，绝不误报成客户人工回信、不刷屏、不推飞书！
                if is_auto_ack:
                    with get_conn() as conn:
                        conn.execute(
                            """
                            INSERT INTO messages (
                                lead_id, account_id, direction, sender, recipient,
                                subject, body_original, body_cn, intent, message_id_header, created_at
                            ) VALUES (?, ?, 'inbound', ?, ?, ?, ?, ?, 'auto_ack', ?, ?)
                            """,
                            (
                                lead["id"], acc["id"], from_em, acc["email"],
                                subj_txt, body_txt, "（系统自动确认送达回执 / noreply，已静默忽略不打扰人工）", msg_id_hdr, now_str(),
                            ),
                        )
                    add_log("自动回执", f"已静默过滤 {lead['company_name']} 的系统自动送达确认 ({from_em})，不打扰人工待办", "info")
                    continue
                # 用 AI 分析回信意图与中文翻译（严禁把外语原文塞进 body_cn 冒充译文！）
                intent = "interested"
                summary_tag = "客户新回信"
                body_cn = ""
                referral_em = ""
                referral_name = ""
                draft_subject = ""
                draft_reply = ""
                draft_reply_cn = ""

                acc_person = (acc.get("sender_person_name") or "").strip()
                if not acc_person or acc_person.lower() == "auto":
                    acc_person = derive_sender_person_from_email(acc.get("email", ""))

                if get_setting("gemini_api_key", "").strip():
                    # 单客户防失控硬限流：同一客户 1 小时内最多允许调 3 次 AI 分析回信，物理杜绝任何异常邮件引发整夜烧钱！
                    now_ts_m = datetime.now().timestamp()
                    hist_map = getattr(self, "_reply_ai_call_history", None)
                    if hist_map is None:
                        hist_map = {}
                        self._reply_ai_call_history = hist_map
                    lid_key = int(lead["id"])
                    recent_ts = [t for t in hist_map.get(lid_key, []) if now_ts_m - t < 3600]
                    hist_map[lid_key] = recent_ts
                    if len(recent_ts) < 3:
                        recent_ts.append(now_ts_m)
                        try:
                            ai_rep = await analyze_incoming_reply(
                                lead,
                                product,
                                item["subject"],
                                item["body"],
                                sender_person_name=acc_person,
                                sender_email=from_em,
                            )
                            intent = ai_rep.get("intent") or "interested"
                            summary_tag = ai_rep.get("summary_tag") or "客户意向回复"
                            body_cn = (ai_rep.get("body_cn") or "").strip()
                            referral_em = (ai_rep.get("extracted_referral_email") or "").strip()
                            referral_name = (ai_rep.get("extracted_referral_name") or "").strip()
                            draft_subject = (ai_rep.get("draft_reply_subject") or "").strip()
                            draft_reply = ai_rep.get("draft_reply_foreign") or ""
                            draft_reply_cn = ai_rep.get("draft_reply_cn") or ""
                        except Exception as exc:
                            add_log("回信翻译", f"首次分析 {lead['company_name']} 来信时遇瞬时异常，正在自动兜底补译: {str(exc)[:80]}", "warn")
                        # 若主分析失败或译文仍未含中文字符，自动走轻量极速翻译兜底补译一次
                        if (item["body"] or "").strip() and len(re.findall(r"[\u4e00-\u9fff]", body_cn)) < 4:
                            try:
                                fb_tr = await translate_foreign_to_chinese(item["body"][:3000], lead)
                                fb_cn = (fb_tr.get("chinese_text") or "").strip()
                                if len(re.findall(r"[\u4e00-\u9fff]", fb_cn)) >= 2:
                                    body_cn = fb_cn
                            except Exception:
                                pass

                with get_conn() as conn:
                    conn.execute(
                        """
                        INSERT INTO messages (
                            lead_id, account_id, direction, sender, recipient,
                            subject, body_original, body_cn, ai_draft_subject, ai_draft_reply, ai_draft_reply_cn,
                            intent, extracted_referral_email, extracted_referral_name, message_id_header, created_at
                        ) VALUES (?, ?, 'inbound', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            lead["id"], acc["id"], from_em, acc["email"],
                            item["subject"], item["body"], body_cn, draft_subject, draft_reply, draft_reply_cn,
                            intent, referral_em, referral_name, msg_id_hdr or f"local-{now_str()}-{from_em}", now_str(),
                        ),
                    )

                    if intent == "unsubscribe":
                        conn.execute(
                            "UPDATE leads SET status = 'blacklisted', next_action_at = '', reply_intent = '客户要求退订' WHERE id = ?",
                            (lead["id"],),
                        )
                    elif intent == "ooo":
                        # 休假自动回复：顺延跟进时间 5 天，不打扰人工
                        delay_dt = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
                        conn.execute(
                            "UPDATE leads SET next_action_at = ?, reply_intent = '休假自动回复' WHERE id = ?",
                            (delay_dt, lead["id"]),
                        )
                    else:
                        # 真实意向回信或同事成功引荐采购邮箱 -> 立即熔断自动跟进，转人工接管！
                        conn.execute(
                            """
                            UPDATE leads SET
                                status = 'replied',
                                next_action_at = '',
                                replied_at = ?,
                                reply_intent = ?,
                                unread_reply = 1,
                                reply_handled = 0,
                                assigned_account_id = CASE WHEN assigned_account_id = 0 THEN ? ELSE assigned_account_id END
                            WHERE id = ?
                            """,
                            (now_str(), summary_tag, acc["id"], lead["id"]),
                        )
                        new_replies += 1

                if intent == "unsubscribe":
                    add_log("退订拦截", f"客户 {lead['company_name']} 回复退订/不需要，已自动永久拉黑停发", "warn")
                elif intent in ("interested", "referral"):
                    add_log(
                        "收到回信",
                        f"客户 {lead['company_name']} ({lead['country']}) 已回信【{summary_tag}】！已停止自动跟进并转人工",
                        "success",
                    )
                    await send_webhook_notification(
                        title="收到海外客户意向回信",
                        company=lead["company_name"],
                        country=lead.get("country") or "",
                        intent_tag=summary_tag,
                        customer_email=referral_em or from_em,
                        body_cn=body_cn,
                        via_account=acc["email"],
                    )

        self.last_poll_bounces = new_bounces
        return new_replies


worker = AutopilotWorker()
