import asyncio
import hashlib
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import openpyxl
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.requests import ClientDisconnect

from .ai_engine import (
    analyze_own_website,
    analyze_product_catalog_media,
    detect_catalog_language,
    evaluate_and_write_outreach,
    extract_pinned_country_from_prompt,
    generate_referral_buyer_pitch,
    is_country_matching_target,
    reset_billing_circuit_breaker,
    translate_chinese_to_customer_lang,
    translate_foreign_to_chinese,
)
from .auth import (
    ADMIN_ROLES,
    COOKIE_NAME,
    SESSION_TTL_SECONDS,
    admin_delete_user,
    admin_reset_password,
    admin_toggle_company,
    admin_toggle_user,
    admin_update_company_quota,
    authenticate_user,
    change_own_password,
    check_rate_limit,
    clear_login_failures,
    create_company_account,
    create_session_token,
    create_sub_account,
    init_auth_db,
    list_active_workspace_ids,
    list_users,
    record_login_failure,
    verify_session_token,
)
from .config import (
    APP_ROOT,
    get_attachments_dir,
    get_current_workspace,
    get_data_dir,
    get_exports_dir,
    get_local_version_info,
    get_uploads_dir,
    is_cloud_mode,
    workspace_context,
)
from .crypto_store import encrypt_secret, is_masked_placeholder
from .customs import company_key, is_table_contact, parse_customs_file, table_contact_note
from .database import (
    add_log,
    check_already_contacted_before_send,
    get_active_product,
    get_all_settings,
    get_conn,
    get_setting,
    init_db,
    is_domain_or_company_duplicate,
    now_str,
    row_to_dict,
    rows_to_list,
    today_str,
    update_settings,
)
from .mailer import (
    SendUncertainError,
    claim_lead_send,
    clean_app_password,
    clear_account_cooldown,
    customer_send_window,
    derive_sender_person_from_email,
    extract_custom_sender_domain,
    mark_lead_transmitting,
    parse_email_address_list,
    record_lead_sent,
    release_lead_send,
    render_account_placeholders,
    reset_daily_counters_if_needed,
    send_email_via_account,
    send_webhook_notification,
    verify_mail_account,
)
from . import catalogs
from .migration import create_export_bundle_zip, import_bundle_merge, import_bundle_replace
from .net_helper import diagnose_gemini_connection, reset_cached_route
from .scraper import get_invalid_email_reason
from .updater import apply_online_update, check_for_updates
from .worker import worker


# 退信客户的唯一判断口径，统计数字与列表筛选共用
_BOUNCED_SQL = "(l.grade_reason LIKE '%系统退信%' OR l.id IN (SELECT lead_id FROM messages WHERE intent = 'bounce'))"


def _need_reply_sql(alias: str = "leads") -> str:
    """判定客户是否处于【待我方人工回复】状态：已回信 + 未手动标为已处理 + 最新一封非退信/非自动回执往来为客户来信(inbound)"""
    return (
        f"{alias}.status = 'replied' AND COALESCE({alias}.reply_handled, 0) = 0 "
        f"AND COALESCE((SELECT msg.direction FROM messages msg WHERE msg.lead_id = {alias}.id "
        f"AND COALESCE(msg.intent, '') NOT IN ('bounce', 'auto_ack', 'verify', 'verify_done', 'verify_reply') ORDER BY msg.id DESC LIMIT 1), 'inbound') = 'inbound'"
    )


# 尚未处理的「真人验证」来信。旧版把它们误归成了休假回复或自动回执，所以同时按标题里的 verify#编号 认，历史来信也能显示出来
_IS_VERIFY_SQL = "({a}.direction = 'inbound' AND COALESCE({a}.intent, '') != 'verify_done' AND ({a}.intent = 'verify' OR {a}.subject LIKE '%verify#%'))"
# 每位客户只取最新一封（旧编号已失效）；之后客户本人已经回信的，说明信已送达，不用再验证
_PENDING_VERIFY_FROM = f"""
    FROM messages v
    JOIN leads l ON l.id = v.lead_id
    LEFT JOIN mail_accounts ma ON ma.id = v.account_id
    WHERE {_IS_VERIFY_SQL.format(a='v')}
      AND l.status != 'blacklisted'
      AND NOT EXISTS (
          SELECT 1 FROM messages n WHERE n.lead_id = v.lead_id AND n.id > v.id AND n.direction = 'inbound'
            AND ({_IS_VERIFY_SQL.format(a='n')}
                 OR COALESCE(n.intent, '') NOT IN ('bounce', 'auto_ack', 'ooo', 'verify', 'verify_done'))
      )
"""


def _count_pending_verify(conn) -> int:
    return int(conn.execute(f"SELECT COUNT(*) AS c {_PENDING_VERIFY_FROM}").fetchone()["c"])


_last_ui_ping_ts: float = 0.0
_has_seen_ui_client: bool = False
_updating_in_progress: bool = False
_close_timer_task: Optional[asyncio.Task] = None


def _touch_ui_heartbeat() -> None:
    global _last_ui_ping_ts, _has_seen_ui_client, _close_timer_task
    _last_ui_ping_ts = time.monotonic()
    _has_seen_ui_client = True
    if _close_timer_task and not _close_timer_task.done():
        _close_timer_task.cancel()
        _close_timer_task = None


def _trigger_graceful_desktop_exit() -> None:
    try:
        (get_data_dir() / ".graceful_exit").write_text("1", encoding="utf-8")
    except Exception:
        pass
    os._exit(0)


async def _desktop_watchdog_loop() -> None:
    """在旧版独立浏览器窗口模式下监控前端存活；若由新版原生 WebView2 客户端 (YINGSUN_NATIVE_PARENT=1) 直接托管则无需心跳自杀"""
    global _last_ui_ping_ts
    if is_cloud_mode() or sys.platform != "win32" or not os.environ.get("YINGSUN_DATA_DIR"):
        return
    if os.environ.get("YINGSUN_NATIVE_PARENT") == "1":
        return
    await asyncio.sleep(45.0)
    prev_tick = time.monotonic()
    while True:
        await asyncio.sleep(5.0)
        now_t = time.monotonic()
        # 若单次 5 秒休眠实际耗时超过 12 秒，说明电脑刚经历系统休眠/挂起唤醒，重置宽限期防误杀！
        if (now_t - prev_tick) > 12.0:
            _last_ui_ping_ts = now_t
            prev_tick = now_t
            continue
        prev_tick = now_t

        if _updating_in_progress:
            continue
        if _has_seen_ui_client and (now_t - _last_ui_ping_ts) > 120.0:
            _trigger_graceful_desktop_exit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if is_cloud_mode():
        init_auth_db()
        for ws_id in list_active_workspace_ids():
            with workspace_context(ws_id):
                init_db()
                reset_daily_counters_if_needed()
    else:
        init_db()
        reset_daily_counters_if_needed()
    worker.start()
    wd_task = asyncio.create_task(_desktop_watchdog_loop())
    yield
    wd_task.cancel()
    await worker.shutdown()


app = FastAPI(title="智拓AI — 全球外贸智能拓客系统", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=400, compresslevel=6)

FRONTEND_DIR = APP_ROOT / "frontend"

_PUBLIC_API_PATHS = {"/api/auth/me", "/api/auth/login", "/api/auth/logout", "/api/ping"}
_initialized_workspaces: set = set()


def _ensure_ws_initialized(ws_id: str) -> None:
    if ws_id not in _initialized_workspaces:
        init_db()
        _initialized_workspaces.add(ws_id)


def _extract_request_token(request: Request) -> str:
    tok = request.cookies.get(COOKIE_NAME) or ""
    if tok:
        return tok
    auth_hdr = (request.headers.get("authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    return ""


def _client_ip_of(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def cloud_auth_and_workspace_middleware(request: Request, call_next):
    if not is_cloud_mode():
        return await call_next(request)

    path = request.url.path
    if not path.startswith("/api/") or path in _PUBLIC_API_PATHS:
        return await call_next(request)

    user = verify_session_token(_extract_request_token(request))
    if not user:
        return JSONResponse({"detail": "登录已失效，请重新登录智拓AI账号"}, status_code=401)
    if path.startswith("/api/admin/") and user.get("role") not in ADMIN_ROLES:
        return JSONResponse({"detail": "当前子账号无权访问管理后台"}, status_code=403)

    request.state.user = user
    with workspace_context(user["workspace_id"]):
        _ensure_ws_initialized(user["workspace_id"])
        return await call_next(request)


_lead_send_locks: Dict[Tuple[str, int], asyncio.Lock] = {}


def _get_lead_lock(lead_id: int) -> asyncio.Lock:
    key = (get_current_workspace() or "__desktop__", int(lead_id))
    lock = _lead_send_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _lead_send_locks[key] = lock
    return lock


class TaskStartReq(BaseModel):
    mode: str = "google_web"
    prompt: str


class AutopilotToggleReq(BaseModel):
    enabled: bool


class ProductUpdateReq(BaseModel):
    name: str
    brand_name: str = ""
    own_website: str = ""
    contact_whatsapp: str = ""
    category_en: str = ""
    selling_points: str = ""
    target_countries: List[str] = []
    hook_strategy: str = ""
    sender_signature: str = ""
    exclude_keywords: str = ""
    followup_days: int = 5


class CatalogLangReq(BaseModel):
    lang: str = ""


class WebsiteAnalyzeReq(BaseModel):
    website_url: str


class LeadUpdateReq(BaseModel):
    email: Optional[str] = None
    subject: Optional[str] = None
    body_foreign: Optional[str] = None
    grade: Optional[str] = None
    status: Optional[str] = None
    manual_tier: Optional[str] = None
    manual_note: Optional[str] = None


class MailAccountReq(BaseModel):
    email: str
    app_password: str
    display_name: str = ""
    sender_person_name: str = ""
    sender_title: str = "Export Manager"
    product_id: int = 0
    smtp_host: str = "smtp.qiye.aliyun.com"
    smtp_port: int = 465
    imap_host: str = "imap.qiye.aliyun.com"
    imap_port: int = 993
    daily_limit: int = 10
    min_interval_min: int = 15
    max_interval_min: int = 30
    enabled: int = 1


class BatchMailAccountReq(BaseModel):
    raw_lines: str
    product_id: int = 0
    sender_title: str = "Export Manager"
    smtp_host: str = "smtp.qiye.aliyun.com"
    smtp_port: int = 465
    imap_host: str = "imap.qiye.aliyun.com"
    imap_port: int = 993
    daily_limit: int = 10
    min_interval_min: int = 15
    max_interval_min: int = 30


class BulkQuotaReq(BaseModel):
    daily_limit: int = 20
    min_interval_min: int = 10
    max_interval_min: int = 20


class TranslateReq(BaseModel):
    chinese_text: str = ""
    foreign_text: str = ""
    direction: str = "to_foreign"
    live_mode: bool = False


class WebhookTestReq(BaseModel):
    webhook_url: str
    webhook_type: str = "feishu"


class UpdateApplyReq(BaseModel):
    download_zip_url: str


class GeminiTestReq(BaseModel):
    gemini_api_key: str = ""
    primary_model: str = "gemini-4-hydrogen"
    gemini_proxy: str = ""


class MarkHandledReq(BaseModel):
    handled: bool = True


class LoginReq(BaseModel):
    username: str
    password: str


class ChangePasswordReq(BaseModel):
    old_password: str
    new_password: str


class AdminCreateSubUserReq(BaseModel):
    username: str
    password: str
    display_name: str = ""
    workspace_mode: str = "isolated"  # isolated=独立业务员空间 / shared=共享同一空间
    shared_workspace_id: str = ""
    workspace_label: str = ""
    target_company: str = ""


class AdminCreateCompanyReq(BaseModel):
    username: str
    password: str
    company_name: str
    display_name: str = ""
    max_sub_accounts: int = 5


class AdminResetPasswordReq(BaseModel):
    new_password: str


class AdminToggleCompanyReq(BaseModel):
    company_name: str
    enabled: int = 0


class AdminUpdateQuotaReq(BaseModel):
    max_sub_accounts: int = 5


# ==================== 0. 云端账号认证、子账号管理与一键数据迁移 ====================

@app.get("/api/auth/me")
async def api_auth_me(request: Request):
    ver = get_local_version_info()
    if not is_cloud_mode():
        return {
            "cloud_mode": False,
            "authenticated": True,
            "user": None,
            "app_name": ver.get("app_name", "智拓AI"),
            "version": ver.get("version", "1.7.2"),
        }
    user = verify_session_token(_extract_request_token(request))
    return {
        "cloud_mode": True,
        "authenticated": bool(user),
        "user": user,
        "app_name": ver.get("app_name", "智拓AI"),
        "version": ver.get("version", "1.7.2"),
    }


@app.post("/api/auth/login")
async def api_auth_login(req: LoginReq, request: Request, response: Response):
    if not is_cloud_mode():
        return {"ok": True, "cloud_mode": False}
    ip = _client_ip_of(request)
    rl_err = check_rate_limit(ip)
    if rl_err:
        raise HTTPException(429, rl_err)
    try:
        user = authenticate_user(req.username, req.password)
    except ValueError as exc:
        raise HTTPException(403, str(exc))
    if not user:
        record_login_failure(ip)
        raise HTTPException(401, "账号或密码错误")

    clear_login_failures(ip)
    with workspace_context(user["workspace_id"]):
        init_db()
    token = create_session_token(user)
    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    )
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )
    return {"ok": True, "user": user}


@app.post("/api/auth/logout")
async def api_auth_logout(response: Response):
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"ok": True}


@app.post("/api/auth/change_password")
async def api_auth_change_password(req: ChangePasswordReq, request: Request, response: Response):
    if not is_cloud_mode():
        raise HTTPException(400, "当前为单机桌面模式，无需修改云端登录密码")
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(401, "请先登录")
    try:
        change_own_password(user["username"], req.old_password, req.new_password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    # 刷新最新 token_version 签发新 Cookie，免掉线
    refreshed = authenticate_user(user["username"], req.new_password)
    if refreshed:
        token = create_session_token(refreshed)
        is_https = (
            request.url.scheme == "https"
            or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
        )
        response.set_cookie(
            key=COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=is_https,
            path="/",
        )
    return {"ok": True, "message": "密码修改成功"}


@app.get("/api/admin/users")
async def api_admin_list_users(request: Request):
    if not is_cloud_mode():
        return {"users": [], "workspaces": [], "companies": []}
    me = getattr(request.state, "user", None) or {}
    if me.get("role") == "super_admin":
        users = list_users()
    else:
        users = list_users(company_filter=me.get("company_group") or "")

    ws_map: Dict[str, Dict[str, Any]] = {}
    comp_map: Dict[str, Dict[str, Any]] = {}
    for u in users:
        wid = u["workspace_id"]
        comp = u.get("company_group") or "未分配公司"
        if wid not in ws_map:
            ws_map[wid] = {
                "workspace_id": wid,
                "workspace_label": u.get("workspace_label") or wid,
                "company_group": comp,
                "member_count": 0,
            }
        ws_map[wid]["member_count"] += 1

        if comp not in comp_map:
            comp_map[comp] = {
                "company_name": comp,
                "boss_username": "",
                "boss_display_name": "",
                "boss_role": "",
                "max_sub_accounts": 0,
                "sub_count": 0,
                "enabled_count": 0,
                "total_count": 0,
                "created_at": u.get("created_at") or "",
            }
        comp_map[comp]["total_count"] += 1
        if u["enabled"]:
            comp_map[comp]["enabled_count"] += 1
        if u["role"] in ("super_admin", "company_admin"):
            comp_map[comp]["boss_username"] = u["username"]
            comp_map[comp]["boss_display_name"] = u["display_name"]
            comp_map[comp]["boss_role"] = u["role"]
            comp_map[comp]["max_sub_accounts"] = int(u.get("max_sub_accounts") or 0)
        else:
            comp_map[comp]["sub_count"] += 1

    return {
        "users": users,
        "workspaces": list(ws_map.values()),
        "companies": list(comp_map.values()),
    }


@app.post("/api/admin/companies")
async def api_admin_create_company(req: AdminCreateCompanyReq, request: Request):
    """平台总控专属：为外部新工厂/新企业开通独立【工厂总账号】"""
    if not is_cloud_mode():
        raise HTTPException(400, "仅云端多租户模式支持开通新工厂账号")
    me = getattr(request.state, "user", None) or {}
    if me.get("role") != "super_admin":
        raise HTTPException(403, "仅平台总控有权开通新工厂总账号")
    try:
        created = create_company_account(
            username=req.username,
            password=req.password,
            company_name=req.company_name,
            display_name=req.display_name,
            max_sub_accounts=req.max_sub_accounts,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    with workspace_context(created["workspace_id"]):
        init_db()
    return {"ok": True, "user": created}


@app.post("/api/admin/companies/toggle")
async def api_admin_toggle_company(req: AdminToggleCompanyReq, request: Request):
    me = getattr(request.state, "user", None) or {}
    try:
        affected = admin_toggle_company(me, req.company_name, req.enabled)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "affected": affected, "enabled": req.enabled}


@app.post("/api/admin/companies/{username}/quota")
async def api_admin_update_company_quota(username: str, req: AdminUpdateQuotaReq, request: Request):
    me = getattr(request.state, "user", None) or {}
    try:
        q = admin_update_company_quota(me, username, req.max_sub_accounts)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "max_sub_accounts": q}


@app.post("/api/admin/users")
async def api_admin_create_sub_user(req: AdminCreateSubUserReq, request: Request):
    """在公司总账号名下开通【本公司业务员子账号】（自动绑定公司名称与隐形防撞单）"""
    if not is_cloud_mode():
        raise HTTPException(400, "仅云端多租户模式支持开通子账号")
    me = getattr(request.state, "user", None) or {}
    try:
        created = create_sub_account(
            operator=me,
            username=req.username,
            password=req.password,
            display_name=req.display_name,
            workspace_mode=req.workspace_mode,
            shared_workspace_id=req.shared_workspace_id,
            workspace_label=req.workspace_label,
            target_company=req.target_company,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    with workspace_context(created["workspace_id"]):
        init_db()
    return {"ok": True, "user": created}


@app.get("/api/admin/overview_stats")
async def api_admin_overview_stats(request: Request, company: str = Query("")):
    """老板业绩监管视图：平台总控可看全平台或按公司筛选；工厂总账号严格仅看自己公司名下成员业绩"""
    if not is_cloud_mode():
        return {"summary": {}, "workspaces": [], "companies": []}

    me = getattr(request.state, "user", None) or {}
    if me.get("role") == "super_admin":
        all_users = list_users()
        all_companies = sorted({(u.get("company_group") or "").strip() for u in all_users if (u.get("company_group") or "").strip()})
        clean_comp = (company or "").strip()
        users = [u for u in all_users if (u.get("company_group") or "").strip() == clean_comp] if clean_comp else all_users
    else:
        my_comp = (me.get("company_group") or "").strip()
        users = list_users(company_filter=my_comp)
        all_companies = [my_comp] if my_comp else []

    ws_groups: Dict[str, Dict[str, Any]] = {}
    for u in users:
        wid = u["workspace_id"]
        if wid not in ws_groups:
            ws_groups[wid] = {
                "workspace_id": wid,
                "workspace_label": u.get("workspace_label") or wid,
                "company_group": u.get("company_group") or "",
                "members": [],
                "any_enabled": False,
                "last_login_at": "",
            }
        ws_groups[wid]["members"].append({
            "username": u["username"],
            "display_name": u["display_name"],
            "role": u["role"],
            "enabled": u["enabled"],
        })
        if u["enabled"]:
            ws_groups[wid]["any_enabled"] = True
        if u.get("last_login_at") and u["last_login_at"] > ws_groups[wid]["last_login_at"]:
            ws_groups[wid]["last_login_at"] = u["last_login_at"]

    yday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    tday_str = today_str()
    rows_out: List[Dict[str, Any]] = []
    totals = {
        "workspaces_count": 0,
        "running_count": 0,
        "online_accounts": 0,
        "sent_today": 0,
        "daily_cap": 0,
        "yesterday_sent": 0,
        "grade_ab": 0,
        "queued_cnt": 0,
        "sent_total": 0,
        "replied_total": 0,
        "pending_replies": 0,
        "bounced_total": 0,
    }

    for wid, meta in ws_groups.items():
        with workspace_context(wid):
            init_db()
            reset_daily_counters_if_needed()
            with get_conn() as conn:
                auto_on = get_setting("autopilot_enabled", "0") == "1"
                accs = conn.execute(
                    "SELECT enabled, sent_today, daily_limit FROM mail_accounts"
                ).fetchall()
                online_accs = sum(1 for a in accs if int(a["enabled"] or 0) == 1)
                sent_today = sum(int(a["sent_today"] or 0) for a in accs if int(a["enabled"] or 0) == 1)
                daily_cap = sum(int(a["daily_limit"] or 0) for a in accs if int(a["enabled"] or 0) == 1)

                yday_sent = conn.execute(
                    "SELECT COUNT(*) AS c FROM messages WHERE direction = 'outbound' AND substr(created_at, 1, 10) = ?",
                    (yday_str,),
                ).fetchone()["c"]
                today_leads = conn.execute(
                    "SELECT COUNT(*) AS c FROM leads WHERE grade IN ('A','B') AND substr(created_at, 1, 10) = ?",
                    (tday_str,),
                ).fetchone()["c"]
                total_sites = conn.execute("SELECT COUNT(*) AS c FROM leads").fetchone()["c"]
                grade_ab = conn.execute("SELECT COUNT(*) AS c FROM leads WHERE grade IN ('A','B')").fetchone()["c"]
                queued_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM leads WHERE status = 'queued' AND email != '' AND body_foreign != ''"
                ).fetchone()["c"]
                sent_total = conn.execute(
                    "SELECT COUNT(*) AS c FROM messages WHERE direction = 'outbound'"
                ).fetchone()["c"]
                replied_total = conn.execute(
                    "SELECT COUNT(*) AS c FROM leads WHERE status = 'replied'"
                ).fetchone()["c"]
                pending_replies = conn.execute(
                    f"SELECT COUNT(*) AS c FROM leads WHERE {_need_reply_sql('leads')}"
                ).fetchone()["c"]
                bounced_total = conn.execute(
                    f"SELECT COUNT(*) AS c FROM leads l WHERE {_BOUNCED_SQL}"
                ).fetchone()["c"]
                top_countries = [
                    r["country"]
                    for r in conn.execute(
                        "SELECT country, COUNT(*) AS c FROM leads WHERE grade IN ('A','B') AND country != '' GROUP BY country ORDER BY c DESC LIMIT 3"
                    ).fetchall()
                ]
                stage = worker.current_stage

        item = {
            **meta,
            "autopilot_enabled": auto_on,
            "worker_stage": stage,
            "online_accounts": int(online_accs),
            "sent_today": int(sent_today),
            "daily_cap": int(daily_cap),
            "yesterday_sent": int(yday_sent or 0),
            "today_ab": int(today_leads or 0),
            "total_sites": int(total_sites or 0),
            "grade_ab": int(grade_ab or 0),
            "queued_cnt": int(queued_cnt or 0),
            "sent_total": int(sent_total or 0),
            "replied_total": int(replied_total or 0),
            "pending_replies": int(pending_replies or 0),
            "bounced_total": int(bounced_total or 0),
            "top_countries": top_countries,
        }
        rows_out.append(item)
        totals["workspaces_count"] += 1
        if auto_on:
            totals["running_count"] += 1
        totals["online_accounts"] += item["online_accounts"]
        totals["sent_today"] += item["sent_today"]
        totals["daily_cap"] += item["daily_cap"]
        totals["yesterday_sent"] += item["yesterday_sent"]
        totals["grade_ab"] += item["grade_ab"]
        totals["queued_cnt"] += item["queued_cnt"]
        totals["sent_total"] += item["sent_total"]
        totals["replied_total"] += item["replied_total"]
        totals["pending_replies"] += item["pending_replies"]
        totals["bounced_total"] += item["bounced_total"]

    return {"summary": totals, "workspaces": rows_out, "companies": all_companies}


@app.post("/api/admin/users/{username}/reset_password")
async def api_admin_reset_password(username: str, req: AdminResetPasswordReq, request: Request):
    me = getattr(request.state, "user", None) or {}
    try:
        admin_reset_password(me, username, req.new_password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.post("/api/admin/users/{username}/toggle")
async def api_admin_toggle_user(username: str, request: Request):
    me = getattr(request.state, "user", None) or {}
    try:
        new_val = admin_toggle_user(me, username)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "enabled": new_val}


@app.delete("/api/admin/users/{username}")
async def api_admin_delete_user(username: str, request: Request):
    me = getattr(request.state, "user", None) or {}
    try:
        admin_delete_user(me, username)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.get("/api/data/export_bundle")
async def api_export_data_bundle():
    """桌面端与云端通用：一键打包导出全部客户、发件、回信、加密邮箱矩阵、API 密钥与产品图册 (.zip)"""
    try:
        zip_path, download_name, _stats = create_export_bundle_zip()
    except Exception as exc:
        raise HTTPException(500, f"打包导出数据失败: {exc}")
    return FileResponse(
        path=str(zip_path),
        media_type="application/zip",
        filename=download_name,
        background=BackgroundTask(shutil.rmtree, zip_path.parent, True),
    )


@app.post("/api/data/import_bundle")
async def api_import_data_bundle(
    file: UploadFile = File(...),
    mode: str = Form("replace"),
):
    """支持覆盖恢复 (replace) 与智能去重合并导入 (merge)，自动修复 Windows 路径与本地梯子代理残留"""
    raw = await file.read()
    if not raw or len(raw) < 100:
        raise HTTPException(400, "上传的文件为空或不是有效的迁移压缩包 (.zip)")
    clean_mode = (mode or "replace").strip().lower()
    if clean_mode not in ("replace", "merge"):
        clean_mode = "replace"
    try:
        if clean_mode == "merge":
            result = import_bundle_merge(raw)
        else:
            result = import_bundle_replace(raw)
        cur_ws = get_current_workspace()
        if cur_ws:
            _initialized_workspaces.discard(cur_ws)
            _ensure_ws_initialized(cur_ws)
        reset_cached_route()
        reset_billing_circuit_breaker()
        return {"ok": True, **result}
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"导入迁移数据包失败: {exc}")


# ==================== 1. 概览与全局状态 ====================

@app.get("/api/ping", include_in_schema=False)
async def api_ping():
    _touch_ui_heartbeat()
    return {"ok": True}


@app.post("/api/window_closed", include_in_schema=False)
async def api_window_closed():
    global _close_timer_task
    if sys.platform != "win32" or not os.environ.get("YINGSUN_DATA_DIR") or _updating_in_progress or os.environ.get("YINGSUN_NATIVE_PARENT") == "1":
        return {"ok": True}

    closed_at = time.monotonic()

    async def _delayed_exit():
        await asyncio.sleep(4.5)
        if not _updating_in_progress and _last_ui_ping_ts <= closed_at:
            _trigger_graceful_desktop_exit()

    if _close_timer_task and not _close_timer_task.done():
        _close_timer_task.cancel()
    _close_timer_task = asyncio.create_task(_delayed_exit())
    return {"ok": True}


@app.get("/api/overview")
async def api_overview(request: Request, response: Response):
    _touch_ui_heartbeat()
    reset_daily_counters_if_needed()
    active_prod = get_active_product()
    pid = active_prod.get("id", 1)
    ver = get_local_version_info()

    # 快速增量版本指纹：若云端状态与客户端缓存完全一致，直接返回 304 Not Modified（0 字节正文，省流量秒响应！）
    with get_conn() as conn:
        fp_row = conn.execute(
            """
            SELECT
                (SELECT COALESCE(MAX(id), 0) FROM activity_logs) AS max_log_id,
                (SELECT COUNT(*) FROM leads WHERE product_id = ?) AS l_cnt,
                (SELECT COALESCE(MAX(id), 0) FROM leads WHERE product_id = ?) AS l_max,
                (SELECT COUNT(*) FROM leads WHERE product_id = ? AND status = 'queued') AS q_cnt,
                (SELECT COUNT(*) FROM leads WHERE status = 'replied') AS r_cnt,
                (SELECT COUNT(*) FROM leads WHERE status = 'replied' AND COALESCE(reply_handled, 0) = 0) AS rh_cnt,
                (SELECT COUNT(*) FROM messages) AS m_cnt,
                (SELECT COALESCE(MAX(id), 0) FROM messages) AS m_max,
                (SELECT COALESCE(SUM(sent_today), 0) || ':' || COALESCE(SUM(daily_limit), 0) || ':' || COUNT(*) || ':' || COALESCE(GROUP_CONCAT(status_note), '') FROM mail_accounts WHERE enabled = 1) AS acc_fp,
                (SELECT COALESCE(value, '0') FROM settings WHERE key = 'autopilot_enabled') AS auto_fp,
                (SELECT COALESCE(value, '') FROM settings WHERE key = 'primary_model') AS model_fp,
                (SELECT COALESCE(value, '') FROM settings WHERE key = 'serper_blocked_until') AS serper_fp,
                (SELECT COALESCE(MAX(id), 0) || ':' || COALESCE(MAX(status), '') FROM search_tasks WHERE product_id = ?) AS task_fp
            """,
            (pid, pid, pid, pid),
        ).fetchone()
        pending_verify = _count_pending_verify(conn)
    fp_raw = (
        f"{ver.get('version','')}|{pid}|{today_str()}|{worker.current_stage}|"
        f"{fp_row['max_log_id']}|{fp_row['l_cnt']}|{fp_row['l_max']}|{fp_row['q_cnt']}|"
        f"{fp_row['r_cnt']}|{fp_row['rh_cnt']}|{fp_row['m_cnt']}|{fp_row['m_max']}|"
        f"{fp_row['acc_fp']}|{fp_row['auto_fp']}|{fp_row['model_fp']}|{fp_row['task_fp']}|{fp_row['serper_fp']}|{pending_verify}|"
        f"{active_prod.get('name','')}|{active_prod.get('catalog_pdf_name','')}|{get_setting('respect_timezone', '1')}"
    )
    etag = '"' + hashlib.md5(fp_raw.encode("utf-8")).hexdigest() + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"

    with get_conn() as conn:
        products = rows_to_list(
            conn.execute("SELECT id, name, brand_name, is_active FROM products ORDER BY id ASC").fetchall()
        )
        accounts = rows_to_list(
            conn.execute(
                """
                SELECT m.id, m.email, m.display_name, m.sender_person_name, m.sender_title,
                       m.product_id, COALESCE(p.name, '全部通用') AS product_name,
                       m.daily_limit, m.min_interval_min, m.max_interval_min,
                       m.sent_today, m.last_sent_at, m.enabled, m.status_note
                FROM mail_accounts m
                LEFT JOIN products p ON m.product_id = p.id
                ORDER BY m.id ASC
                """
            ).fetchall()
        )

        total_sites = conn.execute("SELECT COUNT(*) AS c FROM leads WHERE product_id = ?", (pid,)).fetchone()["c"]
        grade_ab = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND grade IN ('A', 'B')", (pid,)
        ).fetchone()["c"]
        grade_a = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND grade = 'A'", (pid,)
        ).fetchone()["c"]
        grade_b = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND grade = 'B'", (pid,)
        ).fetchone()["c"]
        filtered_c = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND (grade = 'C' OR status IN ('filtered', 'blacklisted'))",
            (pid,),
        ).fetchone()["c"]
        queued_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND status = 'queued'", (pid,)
        ).fetchone()["c"]
        replied_total = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE status = 'replied'"
        ).fetchone()["c"]
        pending_replies = conn.execute(
            f"SELECT COUNT(*) AS c FROM leads WHERE {_need_reply_sql('leads')}"
        ).fetchone()["c"]
        unread_replies = conn.execute(
            f"SELECT COUNT(*) AS c FROM leads WHERE {_need_reply_sql('leads')} AND unread_reply = 1"
        ).fetchone()["c"]
        sent_logs_total = conn.execute(
            "SELECT COUNT(*) AS c FROM messages m JOIN leads l ON m.lead_id = l.id WHERE m.direction = 'outbound' AND l.product_id = ?",
            (pid,),
        ).fetchone()["c"]
        today_s = today_str()
        today_developed = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND grade IN ('A', 'B') AND (substr(created_at, 1, 10) = ? OR substr(last_sent_at, 1, 10) = ?)",
            (pid, today_s, today_s),
        ).fetchone()["c"]
        yday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        yesterday_ab = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND grade IN ('A', 'B') AND substr(created_at, 1, 10) = ?",
            (pid, yday_str),
        ).fetchone()["c"]
        yesterday_sent_total = conn.execute(
            "SELECT COUNT(*) AS c FROM messages m JOIN leads l ON m.lead_id = l.id WHERE m.direction = 'outbound' AND l.product_id = ? AND substr(m.created_at, 1, 10) = ?",
            (pid, yday_str),
        ).fetchone()["c"]

        active_task_row = conn.execute(
            "SELECT id, mode, user_prompt, status, created_at FROM search_tasks WHERE product_id = ? AND status IN ('pending', 'running') ORDER BY id DESC LIMIT 1",
            (pid,),
        ).fetchone()
        pending_analyze_cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM leads WHERE product_id = ? AND COALESCE(batch_id, 0) = 0 AND status IN ('discovered', 'scraped')",
            (pid,),
        ).fetchone()["c"]
        logs = rows_to_list(
            conn.execute("SELECT * FROM activity_logs ORDER BY id DESC LIMIT 30").fetchall()
        )
        recent_replies = rows_to_list(
            conn.execute(
                f"""
                SELECT l.id, l.company_name, l.country, l.reply_intent, l.replied_at,
                       (CASE WHEN {_need_reply_sql('l')} THEN 1 ELSE 0 END) AS need_reply
                FROM leads l WHERE l.status = 'replied'
                ORDER BY need_reply DESC, l.replied_at DESC, l.id DESC LIMIT 4
                """
            ).fetchall()
        )
        queued_rows = conn.execute(
            "SELECT country, COUNT(*) AS c FROM leads WHERE product_id = ? AND status = 'queued' GROUP BY country",
            (pid,),
        ).fetchall()

    # 首页「发信时段」：待发客户最多的 4 个国家；同一国家的中外文写法合并计数，时区未知的不显示
    windows: Dict[str, Dict[str, Any]] = {}
    for r in queued_rows:
        win = customer_send_window(r["country"])
        if win:
            windows.setdefault(win["country"], {**win, "queued": 0})["queued"] += int(r["c"])
    send_windows = sorted(windows.values(), key=lambda w: -w["queued"])[:4]

    enabled_accs = [a for a in accounts if a["enabled"] == 1 and a["product_id"] in (0, pid)]
    sent_today_sum = sum(int(a["sent_today"] or 0) for a in enabled_accs)
    daily_cap_sum = sum(int(a["daily_limit"] or 0) for a in enabled_accs)

    settings = get_all_settings()
    ver = get_local_version_info()

    return {
        "version": ver.get("version", "1.7.3"),
        "cloud_mode": is_cloud_mode(),
        "user": getattr(request.state, "user", None),
        "data_dir": str(get_data_dir()),
        "autopilot_enabled": settings.get("autopilot_enabled") == "1",
        "worker_stage": worker.current_stage,
        "primary_model": settings.get("primary_model", "gemini-4-hydrogen"),
        "has_gemini_key": bool(settings.get("gemini_api_key", "").strip()),
        "has_serper_key": bool(settings.get("serper_api_key", "").strip()),
        "serper_blocked_note": settings.get("serper_blocked_note", "") if now_str() < settings.get("serper_blocked_until", "") else "",
        "active_product": active_prod,
        "active_task": row_to_dict(active_task_row) if active_task_row else None,
        "pending_analyze_cnt": int(pending_analyze_cnt or 0),
        "products": products,
        "stats": {
            "total_sites": total_sites,
            "grade_ab": grade_ab,
            "grade_a": grade_a,
            "grade_b": grade_b,
            "filtered_c": filtered_c,
            "queued_cnt": queued_cnt,
            "sent_today": sent_today_sum,
            "daily_cap": daily_cap_sum,
            "yesterday_ab": yesterday_ab,
            "yesterday_sent_total": yesterday_sent_total,
            "today_developed": today_developed,
            "online_accounts": len(enabled_accs),
            "replied_total": replied_total,
            "pending_replies": pending_replies,
            "unread_replies": unread_replies,
            "pending_verify": pending_verify,
            "sent_logs_total": sent_logs_total,
        },
        "accounts": accounts,
        "logs": logs,
        "recent_replies": recent_replies,
        "send_windows": send_windows,
        "respect_timezone": settings.get("respect_timezone", "1") == "1",
    }


def _pct(part: int, whole: int) -> float:
    return round((part / whole) * 100.0, 1) if whole > 0 else 0.0


def _compute_yesterday_account_stats(conn) -> Dict[int, Dict[str, int]]:
    """计算每个发信邮箱昨日的发信总数、成功送达数、退信数与客户回信数"""
    yday_str = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    stats: Dict[int, Dict[str, int]] = {}

    def _bucket(aid: int) -> Dict[str, int]:
        if aid not in stats:
            stats[aid] = {
                "yesterday_sent": 0,
                "yesterday_success": 0,
                "yesterday_bounced": 0,
                "yesterday_replied": 0,
            }
        return stats[aid]

    bounce_ids = {
        int(r["lead_id"])
        for r in conn.execute("SELECT DISTINCT lead_id FROM messages WHERE intent = 'bounce'").fetchall()
    }
    bounced_lead_ids = {
        int(r["id"])
        for r in conn.execute("SELECT id FROM leads WHERE grade_reason LIKE '%系统退信%'").fetchall()
    } | bounce_ids

    out_rows = conn.execute(
        "SELECT account_id, lead_id FROM messages WHERE direction = 'outbound' AND substr(created_at, 1, 10) = ?",
        (yday_str,),
    ).fetchall()
    for row in out_rows:
        aid = int(row["account_id"] or 0)
        if aid <= 0:
            continue
        b = _bucket(aid)
        b["yesterday_sent"] += 1
        if int(row["lead_id"] or 0) in bounced_lead_ids:
            b["yesterday_bounced"] += 1
        else:
            b["yesterday_success"] += 1

    in_rows = conn.execute(
        """
        SELECT account_id, COALESCE(intent, '') AS intent
        FROM messages
        WHERE direction = 'inbound' AND substr(created_at, 1, 10) = ?
        """,
        (yday_str,),
    ).fetchall()
    for row in in_rows:
        aid = int(row["account_id"] or 0)
        if aid <= 0:
            continue
        intent = (row["intent"] or "").lower()
        if intent in ("bounce", "ooo"):
            continue
        _bucket(aid)["yesterday_replied"] += 1

    return stats


@app.get("/api/analytics")
async def api_analytics(days: int = Query(0, ge=0, le=365)):
    """多维度外贸开发信转化漏斗、送达率、账号健康度与国家/话术对比分析"""
    reset_daily_counters_if_needed()
    active_prod = get_active_product()
    pid = int(active_prod.get("id") or 1)
    cutoff_str = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S") if days > 0 else ""

    with get_conn() as conn:
        leads = rows_to_list(conn.execute("SELECT * FROM leads WHERE product_id = ?", (pid,)).fetchall())
        accounts = rows_to_list(conn.execute("SELECT * FROM mail_accounts ORDER BY id ASC").fetchall())
        bounce_rows = conn.execute("SELECT lead_id, account_id FROM messages WHERE intent = 'bounce'").fetchall()
        bounce_msg_ids = {int(r["lead_id"]) for r in bounce_rows}
        bounce_acc_by_lead = {int(r["lead_id"]): int(r["account_id"] or 0) for r in bounce_rows if int(r["account_id"] or 0) > 0}
        yday_acc_stats = _compute_yesterday_account_stats(conn)

        msg_rows = rows_to_list(
            conn.execute(
                """
                SELECT m.direction, m.intent, m.created_at
                FROM messages m
                JOIN leads l ON m.lead_id = l.id
                WHERE l.product_id = ?
                """,
                (pid,),
            ).fetchall()
        )

    def _is_sent_lead(row: Dict[str, Any]) -> bool:
        return (
            bool((row.get("last_sent_at") or "").strip())
            or row.get("status") in ("sent_1", "sent_2", "replied")
            or int(row["id"]) in bounce_msg_ids
            or ("系统退信" in (row.get("grade_reason") or ""))
        )

    def _is_bounced_lead(row: Dict[str, Any]) -> bool:
        return (int(row["id"]) in bounce_msg_ids) or ("系统退信" in (row.get("grade_reason") or ""))

    def _is_replied_lead(row: Dict[str, Any]) -> bool:
        return row.get("status") == "replied" or bool((row.get("reply_intent") or "").strip())

    def _is_effective_reply(row: Dict[str, Any]) -> bool:
        ri = (row.get("reply_intent") or "").lower()
        if row.get("status") == "blacklisted" or "退订" in ri or "unsubscribe" in ri:
            return False
        if "休假" in ri or ri == "ooo":
            return False
        return row.get("status") == "replied"

    scoped_created = [r for r in leads if not cutoff_str or (r.get("created_at") or "") >= cutoff_str]
    scoped_sent = [r for r in leads if _is_sent_lead(r) and (not cutoff_str or (r.get("last_sent_at") or r.get("created_at") or "") >= cutoff_str)]

    total_discovered = len(scoped_created)
    qualified_ab = sum(1 for r in scoped_created if r.get("grade") in ("A", "B"))
    queued_ready = sum(1 for r in leads if r.get("status") == "queued")
    standby_b = sum(1 for r in leads if r.get("status") == "standby_b")

    sent_total = len(scoped_sent)
    sent_followup_cnt = sum(1 for r in scoped_sent if int(r.get("followup_count") or 0) >= 1 or r.get("status") == "sent_2")
    bounced_cnt = sum(1 for r in scoped_sent if _is_bounced_lead(r))
    delivered_cnt = max(0, sent_total - bounced_cnt)

    replied_list = [r for r in scoped_sent if _is_replied_lead(r)]
    effective_list = [r for r in replied_list if _is_effective_reply(r)]
    ooo_cnt = sum(1 for r in replied_list if "休假" in (r.get("reply_intent") or "").lower() or (r.get("reply_intent") or "").lower() == "ooo")
    unsub_cnt = sum(1 for r in replied_list if r.get("status") == "blacklisted" or "退订" in (r.get("reply_intent") or ""))

    reply_from_first = sum(1 for r in effective_list if int(r.get("followup_count") or 0) == 0)
    reply_from_followup = sum(1 for r in effective_list if int(r.get("followup_count") or 0) >= 1)

    # 1. 按发信账号统计
    acc_map = {int(a["id"]): a for a in accounts if int(a.get("product_id") or 0) in (0, pid)}
    acc_stats: Dict[int, Dict[str, Any]] = {}
    for aid, a in acc_map.items():
        em = a.get("email") or ""
        acc_stats[aid] = {
            "account_id": aid,
            "email": em,
            "person": a.get("sender_person_name") or "Jay",
            "domain": em.split("@")[1] if "@" in em else "",
            "enabled": int(a.get("enabled") or 0),
            "sent_today": int(a.get("sent_today") or 0),
            "daily_limit": int(a.get("daily_limit") or 10),
            "sent_leads": 0,
            "bounced": 0,
            "replied": 0,
            "effective_replied": 0,
        }

    for r in scoped_sent:
        aid = int(r.get("assigned_account_id") or 0) or bounce_acc_by_lead.get(int(r["id"]), 0)
        if aid <= 0:
            continue
        if aid not in acc_stats:
            acc_stats[aid] = {
                "account_id": aid,
                "email": f"已移除账号 #{aid}",
                "person": "—",
                "domain": "",
                "enabled": 0,
                "sent_today": 0,
                "daily_limit": 0,
                "sent_leads": 0,
                "bounced": 0,
                "replied": 0,
                "effective_replied": 0,
            }
        st = acc_stats[aid]
        st["sent_leads"] += 1
        if _is_bounced_lead(r):
            st["bounced"] += 1
        if _is_replied_lead(r):
            st["replied"] += 1
        if _is_effective_reply(r):
            st["effective_replied"] += 1

    by_account = []
    for st in acc_stats.values():
        delivered = max(0, st["sent_leads"] - st["bounced"])
        st["delivered"] = delivered
        st["delivery_rate"] = _pct(delivered, st["sent_leads"])
        st["reply_rate"] = _pct(st["effective_replied"], delivered)
        yd = yday_acc_stats.get(int(st["account_id"]), {})
        st["yesterday_sent"] = int(yd.get("yesterday_sent") or 0)
        st["yesterday_success"] = int(yd.get("yesterday_success") or 0)
        st["yesterday_bounced"] = int(yd.get("yesterday_bounced") or 0)
        st["yesterday_replied"] = int(yd.get("yesterday_replied") or 0)
        by_account.append(st)

    # 2. 按国家统计
    country_agg: Dict[str, Dict[str, Any]] = {}
    for r in scoped_created:
        c_name = (r.get("country") or "未识别国家").strip() or "未识别国家"
        if c_name not in country_agg:
            country_agg[c_name] = {
                "country": c_name,
                "language": r.get("language") or "",
                "total_leads": 0,
                "ab_leads": 0,
                "sent_leads": 0,
                "bounced": 0,
                "replied": 0,
                "effective_replied": 0,
            }
        cs = country_agg[c_name]
        if not cs["language"] and r.get("language"):
            cs["language"] = r["language"]
        cs["total_leads"] += 1
        if r.get("grade") in ("A", "B"):
            cs["ab_leads"] += 1

    for r in scoped_sent:
        c_name = (r.get("country") or "未识别国家").strip() or "未识别国家"
        if c_name not in country_agg:
            country_agg[c_name] = {
                "country": c_name,
                "language": r.get("language") or "",
                "total_leads": 0,
                "ab_leads": 0,
                "sent_leads": 0,
                "bounced": 0,
                "replied": 0,
                "effective_replied": 0,
            }
        cs = country_agg[c_name]
        cs["sent_leads"] += 1
        if _is_bounced_lead(r):
            cs["bounced"] += 1
        if _is_replied_lead(r):
            cs["replied"] += 1
        if _is_effective_reply(r):
            cs["effective_replied"] += 1

    by_country = []
    for cs in country_agg.values():
        delivered = max(0, cs["sent_leads"] - cs["bounced"])
        cs["reply_rate"] = _pct(cs["effective_replied"], delivered)
        by_country.append(cs)
    by_country.sort(key=lambda x: (x["sent_leads"], x["ab_leads"], x["total_leads"]), reverse=True)

    # 3. 按客户等级 & 话术策略对比
    strategy_defs = [
        ("direct_pitch", "A 级：直接介绍产品目录"),
        ("referral_ask", "B 级：请同事引荐采购"),
        ("general_route", "公用邮箱：请求转给采购"),
    ]
    strat_map: Dict[str, Dict[str, Any]] = {
        k: {
            "key": k,
            "label": lbl,
            "sent_leads": 0,
            "bounced": 0,
            "first_replies": 0,
            "followup_replies": 0,
            "effective_replied": 0,
        }
        for k, lbl in strategy_defs
    }
    for r in scoped_sent:
        ang = r.get("outreach_angle") or "direct_pitch"
        if ang not in strat_map:
            ang = "direct_pitch"
        ss = strat_map[ang]
        ss["sent_leads"] += 1
        if _is_bounced_lead(r):
            ss["bounced"] += 1
        if _is_effective_reply(r):
            ss["effective_replied"] += 1
            if int(r.get("followup_count") or 0) >= 1:
                ss["followup_replies"] += 1
            else:
                ss["first_replies"] += 1

    by_strategy = []
    for ss in strat_map.values():
        delivered = max(0, ss["sent_leads"] - ss["bounced"])
        ss["delivery_rate"] = _pct(delivered, ss["sent_leads"])
        ss["reply_rate"] = _pct(ss["effective_replied"], delivered)
        by_strategy.append(ss)

    # 4. 近 14 天每日发信与回信趋势
    trend_days = []
    day_buckets: Dict[str, Dict[str, int]] = {}
    for offset in range(13, -1, -1):
        d_key = (datetime.now() - timedelta(days=offset)).strftime("%Y-%m-%d")
        day_buckets[d_key] = {"outbound": 0, "replies": 0, "bounces": 0}
        trend_days.append(d_key)

    for m in msg_rows:
        d_key = (m.get("created_at") or "")[:10]
        if d_key not in day_buckets:
            continue
        if m.get("direction") == "outbound":
            day_buckets[d_key]["outbound"] += 1
        elif m.get("direction") == "inbound":
            if (m.get("intent") or "") == "bounce":
                day_buckets[d_key]["bounces"] += 1
            else:
                day_buckets[d_key]["replies"] += 1

    daily_trend = [{"date": d, "label": d[5:], **day_buckets[d]} for d in trend_days]

    # 5. 智能诊断结论
    delivery_rate = _pct(delivered_cnt, sent_total)
    effective_reply_rate = _pct(len(effective_list), delivered_cnt)
    bounce_rate = _pct(bounced_cnt, sent_total)

    diagnosis: List[str] = []
    if sent_total == 0:
        diagnosis.append("还没有发出开发信。先到「系统设置」添加并测试邮箱，再打开左下角的自动运行。")
    elif sent_total < 30:
        diagnosis.append(f"目前只给 {sent_total} 家客户发过信，数量还少。发满 100–200 家后，回信率才有参考价值。")
    else:
        if effective_reply_rate >= 3.0:
            diagnosis.append(f"有效回信率 {effective_reply_rate}%，高于冷邮件 1%–2% 的常见水平，选词和开发信可以保持现在的做法。")
        elif effective_reply_rate >= 1.0:
            diagnosis.append(f"有效回信率 {effective_reply_rate}%，属于正常水平。可以看看哪个国家、哪种开发信回信更多，多发那一类。")
        else:
            diagnosis.append(f"已发 {sent_total} 家，有效回信率 {effective_reply_rate}%，偏低。请先到企业邮箱后台确认 SPF 和 DKIM 正常，再给自己的 Gmail 或 Outlook 发一封，看有没有进垃圾箱。")

    if sent_total >= 10:
        if bounce_rate >= 8.0:
            diagnosis.append(f"退信率 {bounce_rate}%，偏高，说明有些邮箱已经失效或被对方拦截。建议检查旧的海关表格，或调低每个邮箱的每日上限。")
        else:
            diagnosis.append(f"送达率 {delivery_rate}%，退信 {bounced_cnt} 家，邮箱状态正常。")

    if sent_followup_cnt > 0:
        follow_tip = f"又带来 {reply_from_followup} 家" if reply_from_followup else "还没有带来新的"
        diagnosis.append(f"首封信带来 {reply_from_first} 家有意向的客户，5 天后的跟进信{follow_tip}。")

    return {
        "product_name": active_prod.get("name") or "主营产品",
        "days": days,
        "summary": {
            "total_discovered": total_discovered,
            "qualified_ab": qualified_ab,
            "queued_ready": queued_ready,
            "standby_b": standby_b,
            "sent_total": sent_total,
            "sent_followup": sent_followup_cnt,
            "bounced": bounced_cnt,
            "delivered": delivered_cnt,
            "delivery_rate": delivery_rate,
            "bounce_rate": bounce_rate,
            "total_replied": len(replied_list),
            "effective_replied": len(effective_list),
            "effective_reply_rate": effective_reply_rate,
            "ooo_cnt": ooo_cnt,
            "unsub_cnt": unsub_cnt,
            "reply_from_first": reply_from_first,
            "reply_from_followup": reply_from_followup,
        },
        "by_account": by_account,
        "by_country": by_country,
        "by_strategy": by_strategy,
        "daily_trend": daily_trend,
        "diagnosis": diagnosis,
    }


@app.post("/api/autopilot/toggle")
async def api_toggle_autopilot(req: AutopilotToggleReq):
    update_settings({"autopilot_enabled": "1" if req.enabled else "0"})
    if req.enabled:
        reset_billing_circuit_breaker()
    worker.sync_sleep_prevention()
    add_log("总开关", "已开启自动运行" if req.enabled else "已暂停自动运行", "info")
    return {"ok": True, "autopilot_enabled": req.enabled}


# ==================== 2. 产品线管理 + AI 自动读图册/读官网 ====================

@app.get("/api/products")
async def api_list_products():
    with get_conn() as conn:
        rows = rows_to_list(conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall())
    for r in rows:
        try:
            r["target_countries_list"] = json.loads(r.get("target_countries") or "[]")
        except Exception:
            r["target_countries_list"] = []
    return {"products": rows}


@app.post("/api/products")
async def api_create_product(req: ProductUpdateReq):
    with get_conn() as conn:
        conn.execute("UPDATE products SET is_active = 0")
        cur = conn.execute(
            """
            INSERT INTO products (
                name, brand_name, own_website, contact_whatsapp, category_en,
                selling_points, target_countries, hook_strategy, sender_signature,
                exclude_keywords, followup_days, is_active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                req.name.strip(),
                req.brand_name.strip(),
                req.own_website.strip(),
                req.contact_whatsapp.strip(),
                req.category_en.strip(),
                req.selling_points.strip(),
                json.dumps(req.target_countries, ensure_ascii=False),
                req.hook_strategy.strip(),
                req.sender_signature.strip(),
                req.exclude_keywords.strip(),
                req.followup_days,
                now_str(),
            ),
        )
        new_id = cur.lastrowid
    add_log("产品切换", f"已新建产品线并切换过去：{req.name}", "info")
    return {"ok": True, "id": new_id}


@app.put("/api/products/{prod_id}")
async def api_update_product(prod_id: int, req: ProductUpdateReq):
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE products SET
                name = ?, brand_name = ?, own_website = ?, contact_whatsapp = ?,
                category_en = ?, selling_points = ?, target_countries = ?,
                hook_strategy = ?, sender_signature = ?, exclude_keywords = ?, followup_days = ?
            WHERE id = ?
            """,
            (
                req.name.strip(),
                req.brand_name.strip(),
                req.own_website.strip(),
                req.contact_whatsapp.strip(),
                req.category_en.strip(),
                req.selling_points.strip(),
                json.dumps(req.target_countries, ensure_ascii=False),
                req.hook_strategy.strip(),
                req.sender_signature.strip(),
                req.exclude_keywords.strip(),
                req.followup_days,
                prod_id,
            ),
        )
    add_log("产品配置", f"已保存「{req.name}」的资料和落款", "info")
    return {"ok": True}


@app.post("/api/products/{prod_id}/activate")
async def api_activate_product(prod_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT name FROM products WHERE id = ?", (prod_id,)).fetchone()
        if not row:
            raise HTTPException(404, "产品不存在")
        conn.execute("UPDATE products SET is_active = 0")
        conn.execute("UPDATE products SET is_active = 1 WHERE id = ?", (prod_id,))
    return {"ok": True, "name": row["name"]}


@app.post("/api/products/{prod_id}/analyze_catalog")
async def api_analyze_product_catalog(prod_id: int, file: UploadFile = File(...)):
    """上传 PDF 产品图册或产品图片，由 Gemini 4 Hydrogen 视觉阅读自动生成产品卖点并存为默认目录附件"""
    raw_bytes = await file.read()
    fname = Path(file.filename or "catalog.pdf").name
    ext = Path(fname).suffix.lower()

    mime_map = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }
    mime_type = mime_map.get(ext) or mimetypes.guess_type(fname)[0] or "application/pdf"
    if mime_type not in ("application/pdf", "image/png", "image/jpeg", "image/webp"):
        raise HTTPException(400, "请上传 PDF 图册 (.pdf) 或高清产品图 (.jpg / .png / .webp)")

    if ext == ".pdf" and prod_id > 0:
        tmp = get_uploads_dir() / f"{secrets.token_hex(8)}.part"
        tmp.write_bytes(raw_bytes)
        try:
            catalogs.add_catalog(prod_id, tmp, _safe_attachment_name(fname))
        except LookupError as exc:
            raise HTTPException(404, str(exc))
        finally:
            tmp.unlink(missing_ok=True)

    try:
        parsed = await analyze_product_catalog_media(raw_bytes, mime_type=mime_type, filename=fname)
    except Exception as exc:
        raise HTTPException(500, f"AI 解析产品图册失败: {exc}")

    add_log("图册解析", f"已读完《{fname}》，提取了产品卖点" + ("，并设为回信的默认附件" if ext == ".pdf" else ""), "success")
    return {
        "ok": True,
        "catalog_saved_name": fname if ext == ".pdf" else "",
        "analysis": parsed,
    }


def _product_or_404(prod_id: int) -> Dict[str, Any]:
    with get_conn() as conn:
        prod = row_to_dict(conn.execute("SELECT * FROM products WHERE id = ?", (prod_id,)).fetchone())
    if not prod:
        raise HTTPException(404, "产品不存在")
    return prod


@app.get("/api/products/{prod_id}/catalogs")
async def api_list_catalogs(prod_id: int):
    prod = _product_or_404(prod_id)
    return {"catalogs": [catalogs.public_view(c) for c in catalogs.list_catalogs(prod)], "langs": catalogs.lang_options()}


@app.post("/api/products/{prod_id}/catalogs")
async def api_add_catalog(prod_id: int, request: Request):
    """请求体就是 PDF 文件本身，边收边写盘"""
    _product_or_404(prod_id)
    got = await _receive_upload(request)
    if got is None:
        return Response(status_code=204)
    part, name, _size = got
    try:
        with part.open("rb") as fh:
            if b"%PDF" not in fh.read(1024):
                raise HTTPException(400, "图册只支持 PDF，请先导出成 PDF 再上传")
        entry = catalogs.add_catalog(prod_id, part, name)
    finally:
        part.unlink(missing_ok=True)
    lang = catalogs.lang_name(entry["lang"])
    add_log("产品图册", f"已添加图册《{name}》" + (f"，语言是{lang}" if lang else ""), "success")
    return {"catalog": catalogs.public_view(entry)}


@app.post("/api/products/{prod_id}/catalogs/{cid}/detect_lang")
async def api_detect_catalog_lang(prod_id: int, cid: str):
    """文件名看不出语言时，让 AI 看一眼图册"""
    try:
        path = catalogs.catalog_path(catalogs.get_catalog(_product_or_404(prod_id), cid))
        if path is None:
            raise LookupError("图册文件不见了，请重新上传")
        code = catalogs.lang_code(await detect_catalog_language(await asyncio.to_thread(path.read_bytes)))
        entry = catalogs.get_catalog(_product_or_404(prod_id), cid)
        if code and not entry["lang"]:  # 等 AI 的时候用户可能已经自己选好了，以用户的为准
            entry = catalogs.set_catalog_lang(prod_id, cid, code)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except Exception as exc:
        raise HTTPException(500, f"AI 没认出图册的语言：{exc}")
    return {"catalog": catalogs.public_view(entry)}


@app.post("/api/products/{prod_id}/catalogs/{cid}/analyze")
async def api_analyze_saved_catalog(prod_id: int, cid: str):
    """用已上传的图册填写品类和卖点"""
    try:
        entry = catalogs.get_catalog(_product_or_404(prod_id), cid)
        path = catalogs.catalog_path(entry)
        if path is None:
            raise LookupError("图册文件不见了，请重新上传")
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    try:
        parsed = await analyze_product_catalog_media(await asyncio.to_thread(path.read_bytes), mime_type="application/pdf", filename=entry["name"])
    except Exception as exc:
        raise HTTPException(500, f"AI 没读成这本图册：{exc}")
    add_log("图册解析", f"已读完《{entry['name']}》，提取了产品卖点", "success")
    return {"analysis": parsed}


@app.put("/api/products/{prod_id}/catalogs/{cid}")
async def api_set_catalog_lang(prod_id: int, cid: str, req: CatalogLangReq):
    try:
        return {"catalog": catalogs.public_view(catalogs.set_catalog_lang(prod_id, cid, req.lang.strip()))}
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/products/{prod_id}/catalogs/{cid}")
async def api_remove_catalog(prod_id: int, cid: str):
    try:
        gone = catalogs.remove_catalog(prod_id, cid)
    except LookupError as exc:
        raise HTTPException(404, str(exc))
    add_log("产品图册", f"已删除图册《{gone['name']}》", "info")
    return {"ok": True}


@app.post("/api/products/analyze_website")
async def api_analyze_own_site(req: WebsiteAnalyzeReq):
    url = req.website_url.strip()
    if not url:
        raise HTTPException(400, "请输入我方官网网址")
    try:
        res = await analyze_own_website(url)
    except Exception as exc:
        raise HTTPException(500, f"读取官网失败: {exc}")
    add_log("官网读取", f"已从 {url} 提取产品系列和卖点", "success")
    return {"ok": True, "analysis": res}


# ==================== 3. 发起 Google 全球 / 地图拓客任务 ====================

@app.post("/api/tasks/start")
async def api_start_search_task(req: TaskStartReq):
    gemini_key = get_setting("gemini_api_key", "").strip()
    serper_key = get_setting("serper_api_key", "").strip()
    if not gemini_key or not serper_key:
        missing = []
        if not gemini_key:
            missing.append("Gemini API Key")
        if not serper_key:
            missing.append("Serper 谷歌搜索 Key")
        raise HTTPException(400, f"请先到「系统设置」填写 {' 和 '.join(missing)}")

    prod = get_active_product()
    prompt_txt = req.prompt.strip()
    if not prompt_txt:
        raise HTTPException(400, "请输入拓客需求描述")

    pinned = extract_pinned_country_from_prompt(prompt_txt)
    pinned_country = pinned["country"] if pinned else ""
    paused_other_cnt = 0

    cancelled_old_tasks = 0
    cleared_old_buf = 0
    with get_conn() as conn:
        # 发起新搜客任务时，自动终止历史尚未跑完的旧任务并释放旧缓冲，防止旧任务抢占队列、新任务被卡在后面！
        c_old = conn.execute(
            "UPDATE search_tasks SET status = 'cancelled' WHERE product_id = ? AND status IN ('pending', 'running', 'paused')",
            (prod["id"],),
        )
        cancelled_old_tasks = c_old.rowcount or 0
        c_buf = conn.execute(
            """
            UPDATE leads
            SET status = 'filtered', grade = 'C',
                grade_reason = '已切换全新拓客任务，自动释放旧任务未分析的候选缓冲（节省API额度）'
            WHERE product_id = ? AND COALESCE(batch_id, 0) = 0 AND status IN ('discovered', 'scraped')
            """,
            (prod["id"],),
        )
        cleared_old_buf = c_buf.rowcount or 0

        cur = conn.execute(
            """
            INSERT INTO search_tasks (product_id, mode, user_prompt, status, created_at)
            VALUES (?, ?, ?, 'pending', ?)
            """,
            (prod["id"], req.mode, prompt_txt, now_str()),
        )
        tid = cur.lastrowid
        # 若新任务锁定了单一国家（如沙特阿拉伯），自动暂缓数据库里其他国家遗留的待发第1封队列（如历史巴西线索），彻底杜绝混发与撞客！
        if pinned_country:
            q_rows = conn.execute(
                "SELECT id, country, email, raw_snippet FROM leads WHERE product_id = ? AND status = 'queued'",
                (prod["id"],),
            ).fetchall()
            other_ids = [
                r["id"] for r in q_rows
                if (r["country"] or "").strip() and not is_country_matching_target(r["country"], pinned_country)
                and not is_table_contact(dict(r))  # 用户自己上传的名单照常发
            ]
            for oid in other_ids:
                conn.execute("UPDATE leads SET status = 'standby_b' WHERE id = ?", (oid,))
            paused_other_cnt = len(other_ids)

    update_settings({"autopilot_enabled": "1", "active_target_country": pinned_country})
    worker.sync_sleep_prevention()
    mode_cn = "谷歌地图" if req.mode == "google_maps" else "谷歌搜索"
    replace_tip = "，上一个任务已停止" if (cancelled_old_tasks or cleared_old_buf) else ""
    add_log("启动任务", f"用{mode_cn}找客户：{prompt_txt[:60]}{replace_tip}", "info")
    if pinned_country:
        extra_tip = f"，其他国家的 {paused_other_cnt} 家待发客户先暂缓" if paused_other_cnt else ""
        add_log("锁定国家", f"这次只给{pinned_country}的客户发信{extra_tip}", "info")
    return {"ok": True, "task_id": tid, "pinned_country": pinned_country, "paused_other_country": paused_other_cnt}


@app.post("/api/tasks/cancel")
async def api_cancel_search_tasks():
    """一键彻底终止当前所有进行中的搜客与AI筛选任务（瞬间止损API消耗），但不影响正常发信、自动跟进和客户回信监控！"""
    prod = get_active_product()
    pid = int(prod["id"])
    with get_conn() as conn:
        c_t = conn.execute(
            "UPDATE search_tasks SET status = 'cancelled' WHERE product_id = ? AND status IN ('pending', 'running', 'paused')",
            (pid,),
        )
        cancelled_tasks = c_t.rowcount or 0
        c_b = conn.execute(
            """
            UPDATE leads
            SET status = 'filtered', grade = 'C',
                grade_reason = '用户手动终止搜客任务，已停止抓取与AI分析以节省API额度'
            WHERE product_id = ? AND COALESCE(batch_id, 0) = 0 AND status IN ('discovered', 'scraped')
            """,
            (pid,),
        )
        cleared_buf = c_b.rowcount or 0
    if cancelled_tasks or cleared_buf:
        worker.current_stage = "搜客已停止，发信和收信照常"
        add_log(
            "停止搜客",
            f"已停止搜客，{cleared_buf} 家还没分析的公司已跳过，发信和收信不受影响",
            "warn",
        )
    return {"ok": True, "cancelled_tasks": cancelled_tasks, "cleared_buffer": cleared_buf}


# ==================== 4. 海关老数据 Excel / CSV 导入与查询 ====================

@app.post("/api/customs/upload")
async def api_upload_customs(file: UploadFile = File(...)):
    raw_bytes = await file.read()
    fname = file.filename or "customs.xlsx"
    try:
        parsed = parse_customs_file(raw_bytes, fname)
    except Exception as exc:
        raise HTTPException(400, str(exc))

    prod = get_active_product()
    records = parsed.get("records") or []
    if not records:
        raise HTTPException(400, "表格里没有找到公司名称，请检查有没有「公司」或「Company」这一列")

    # 以前上传时领英链接被误当成官网而淘汰、从没发过信的客户：重新上传就接着处理，不算重复
    with get_conn() as conn:
        redo = {
            company_key(r["company_name"]): int(r["id"])
            for r in conn.execute(
                "SELECT id, company_name FROM leads WHERE product_id = ? AND source = 'customs_excel' AND status = 'filtered' "
                "AND grade_reason LIKE '第三方平台%' AND COALESCE(last_sent_at, '') = ''",
                (prod["id"],),
            ).fetchall()
        }

    def _is_dup(rec: Dict[str, Any]) -> bool:
        if rec["pre_filtered"] == "1":
            return False
        fresh = bool(rec["email"]) or company_key(rec["company_name"]) in redo
        return is_domain_or_company_duplicate(
            rec.get("domain") or "", rec["company_name"], int(prod["id"]), skip_never_contacted=fresh
        )

    dup_flags = [_is_dup(rec) for rec in records]

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO customs_batches (
                product_id, filename, total_rows, unique_companies,
                processed_count, filtered_invalid, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'processing', ?)
            """,
            (
                prod["id"],
                fname,
                parsed["total_rows"],
                parsed["unique_count"],
                parsed["skipped_logistics"],
                parsed["skipped_logistics"],
                now_str(),
            ),
        )
        batch_id = cur.lastrowid

        added_to_pipeline = 0
        for rec, is_dup in zip(records, dup_flags):
            if rec["pre_filtered"] == "1":
                conn.execute(
                    """
                    INSERT INTO leads (
                        product_id, batch_id, company_name, country, source,
                        raw_snippet, grade, grade_reason, status, created_at
                    ) VALUES (?, ?, ?, ?, 'customs_excel', ?, 'C', ?, 'filtered', ?)
                    """,
                    (
                        prod["id"],
                        batch_id,
                        rec["company_name"],
                        rec["country"],
                        rec["goods_desc"],
                        f"已过滤 ({rec['filter_reason']})",
                        now_str(),
                    ),
                )
                continue

            dom = rec.get("domain") or ""
            if is_dup:
                conn.execute(
                    """
                    INSERT INTO leads (
                        product_id, batch_id, company_name, domain, website, country,
                        source, grade, grade_reason, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'customs_excel', 'C', '历史客户库已存在该域名或公司名，自动防重跳过', 'filtered', ?)
                    """,
                    (prod["id"], batch_id, rec["company_name"], dom, rec["website"], rec["country"], now_str()),
                )
                conn.execute(
                    "UPDATE customs_batches SET processed_count = processed_count + 1, filtered_invalid = filtered_invalid + 1 WHERE id = ?",
                    (batch_id,),
                )
                continue

            init_status = "discovered" if dom else "customs_need_web"
            goods = f"表格里的商品: {rec['goods_desc']}" if rec["goods_desc"] else ""
            old_id = redo.pop(company_key(rec["company_name"]), 0)
            fields = (
                prod["id"],
                batch_id,
                rec["company_name"],
                dom,
                rec["website"],
                rec["email"],
                rec["email_role"],
                rec["contact_person"],
                rec["country"],
                " | ".join(x for x in (table_contact_note(rec), goods) if x) or "表格导入",
                init_status,
                now_str(),
            )
            if old_id:
                conn.execute(
                    """
                    UPDATE leads SET
                        product_id = ?, batch_id = ?, company_name = ?, domain = ?, website = ?, email = ?, email_role = ?,
                        contact_person = ?, country = ?, raw_snippet = ?, status = ?, created_at = ?,
                        grade = 'PENDING', grade_reason = '', fail_count = 0, retry_after = ''
                    WHERE id = ?
                    """,
                    (*fields, old_id),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO leads (
                        product_id, batch_id, company_name, domain, website, email, email_role, contact_person,
                        country, raw_snippet, status, created_at, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'customs_excel')
                    """,
                    fields,
                )
            added_to_pipeline += 1

    update_settings({"autopilot_enabled": "1"})
    worker.sync_sleep_prevention()
    add_log(
        "海关导入",
        f"《{fname}》共 {parsed['total_rows']} 行，去重后 {parsed['unique_count']} 家，其中 {parsed['contact_count']} 家自带联系人邮箱，"
        f"去掉货代 {parsed['skipped_logistics']} 家，{added_to_pipeline} 家开始核实",
        "success",
    )
    return {"ok": True, "batch_id": batch_id, "added": added_to_pipeline, "summary": parsed}


@app.get("/api/customs/data")
async def api_get_customs_data():
    prod = get_active_product()
    with get_conn() as conn:
        batches = rows_to_list(
            conn.execute(
                "SELECT * FROM customs_batches WHERE product_id = ? ORDER BY id DESC LIMIT 10",
                (prod["id"],),
            ).fetchall()
        )
        leads = rows_to_list(
            conn.execute(
                """
                SELECT id, company_name, country, domain, website, email, phone_whatsapp,
                       grade, score, grade_reason, status, created_at
                FROM leads
                WHERE product_id = ? AND source = 'customs_excel'
                ORDER BY id DESC LIMIT 150
                """,
                (prod["id"],),
            ).fetchall()
        )
    return {"batches": batches, "leads": leads}


# ==================== 5. 客户管理、手动操作与导出 Excel ====================

_LEAD_LIST_COLS = (
    "l.id, l.product_id, l.company_name, l.domain, l.website, l.country, l.language, "
    "l.email, l.email_role, l.phone_whatsapp, l.contact_person, l.grade, l.score, "
    "l.grade_reason, l.outreach_angle, l.subject, l.status, l.assigned_account_id, "
    "l.last_sent_at, l.replied_at, l.reply_intent, l.unread_reply, l.manual_tier, "
    "l.manual_note, l.reply_handled, l.created_at, "
    "CASE WHEN COALESCE(l.body_foreign, '') != '' THEN 1 ELSE 0 END AS has_body"
)


@app.get("/api/leads")
async def api_list_leads(
    request: Request,
    response: Response,
    grade: str = Query("A"),
    q: str = Query(""),
    reply_filter: str = Query(""),
    country: str = Query(""),
    limit: int = Query(250, ge=1, le=20000),
):
    prod = get_active_product()
    pid = prod["id"]
    need_sql = _need_reply_sql("l")
    # 仅返回列表摘要列（剥离 site_summary / raw_snippet / body_foreign / body_cn 等大文本），体积缩小 30~160 倍！
    head = f"SELECT {_LEAD_LIST_COLS}, (CASE WHEN {need_sql} THEN 1 ELSE 0 END) AS need_reply"
    sql = " FROM leads l WHERE l.product_id = ?"
    params: List[Any] = [pid]

    if grade == "TODAY":
        today_s = today_str()
        sql += " AND l.grade IN ('A', 'B') AND (substr(l.created_at, 1, 10) = ? OR substr(l.last_sent_at, 1, 10) = ?)"
        params.extend([today_s, today_s])
    elif grade == "A":
        sql += " AND l.grade = 'A'"
    elif grade == "B":
        sql += " AND l.grade = 'B'"
    elif grade == "NEED_REPLY":
        sql += f" AND ({need_sql})"
    elif grade == "BOUNCED":
        sql += f" AND {_BOUNCED_SQL}"
    elif grade == "REPLIED":
        rf = (reply_filter or "").strip()
        if rf == "ooo":
            sql += " AND (l.reply_intent LIKE '%休假%' OR lower(l.reply_intent) = 'ooo')"
        else:
            sql += " AND (l.status = 'replied' OR (l.replied_at != '' AND l.status != 'blacklisted') OR l.reply_intent LIKE '%休假%' OR lower(l.reply_intent) = 'ooo')"
            if rf == "need_reply":
                sql += f" AND ({need_sql})"
            elif rf == "handled":
                sql += f" AND NOT ({need_sql})"
            elif rf == "ungraded":
                sql += " AND COALESCE(l.manual_tier, '') = ''"
            elif rf in ("S", "A", "B", "C"):
                sql += " AND l.manual_tier = ?"
                params.append(rf)
            elif rf == "interested":
                sql += " AND (l.reply_intent LIKE '%意向%' OR l.reply_intent LIKE '%询%' OR l.reply_intent LIKE '%目录%' OR lower(l.reply_intent) LIKE '%interested%')"
            elif rf == "referral":
                sql += " AND (l.reply_intent LIKE '%转%' OR l.reply_intent LIKE '%引荐%' OR lower(l.reply_intent) LIKE '%referral%')"
    elif grade == "C":
        sql += " AND (l.grade = 'C' OR l.status IN ('filtered', 'blacklisted'))"
    elif grade == "PENDING":
        sql += " AND l.status IN ('customs_need_web', 'discovered', 'scraped')"

    if country.strip():
        sql += " AND l.country = ?"
        params.append(country.strip())

    if q.strip():
        like = f"%{q.strip()}%"
        sql += " AND (l.company_name LIKE ? OR l.domain LIKE ? OR l.email LIKE ? OR l.country LIKE ?)"
        params.extend([like, like, like, like])

    count_sql = "SELECT COUNT(*) AS c" + sql
    if grade == "TODAY":
        sql += " ORDER BY COALESCE(NULLIF(l.last_sent_at, ''), l.created_at) DESC, l.id DESC"
    elif grade == "NEED_REPLY":
        sql += " ORDER BY l.replied_at DESC, l.id DESC"
    elif grade == "REPLIED":
        sql += " ORDER BY need_reply DESC, CASE COALESCE(l.manual_tier, '') WHEN 'S' THEN 0 WHEN 'A' THEN 1 WHEN 'B' THEN 2 WHEN '' THEN 3 ELSE 4 END, l.replied_at DESC, l.id DESC"
    else:
        sql += " ORDER BY l.score DESC, l.id DESC"
    with get_conn() as conn:
        items = rows_to_list(conn.execute(f"{head}{sql} LIMIT ?", (*params, limit)).fetchall())
        total = conn.execute(count_sql, params).fetchone()["c"] if len(items) >= limit else len(items)
        c_rows = conn.execute(
            "SELECT country, COUNT(*) AS cnt FROM leads WHERE product_id = ? AND country != '' GROUP BY country ORDER BY cnt DESC",
            (pid,),
        ).fetchall()
        countries = [{"country": r["country"], "count": r["cnt"]} for r in c_rows]
    payload = {"leads": items, "total": total, "countries": countries}
    etag = '"' + hashlib.md5(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest() + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return payload


@app.get("/api/leads/{lead_id:int}")  # 限定数字，否则会抢走 /api/leads/export
async def api_get_lead_detail(lead_id: int):
    """按需拉取单个客户的完整详情与双语开发信原文（仅 ~2KB，避免列表接口传输 MB 级冗余正文）"""
    need_sql = _need_reply_sql("l")
    with get_conn() as conn:
        row = conn.execute(
            f"SELECT l.*, (CASE WHEN {need_sql} THEN 1 ELSE 0 END) AS need_reply FROM leads l WHERE l.id = ?",
            (lead_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "客户不存在")
    return {"lead": row_to_dict(row)}


@app.put("/api/leads/{lead_id}")
async def api_update_lead(lead_id: int, req: LeadUpdateReq):
    fields = []
    vals: List[Any] = []
    for k in ("email", "subject", "body_foreign", "grade", "status", "manual_tier", "manual_note"):
        v = getattr(req, k)
        if v is not None:
            if k == "manual_tier":
                v_clean = str(v).strip().upper()
                if v_clean not in ("", "S", "A", "B", "C"):
                    raise HTTPException(400, "评级无效")
                v = v_clean
            fields.append(f"{k} = ?")
            vals.append(v)
    if not fields:
        return {"ok": True}
    vals.append(lead_id)
    with get_conn() as conn:
        conn.execute(f"UPDATE leads SET {', '.join(fields)} WHERE id = ?", vals)
    return {"ok": True}


@app.post("/api/leads/{lead_id}/rewrite")
async def api_rewrite_lead_outreach(lead_id: int):
    with get_conn() as conn:
        lead = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
        if not lead:
            raise HTTPException(404, "客户不存在")
        if lead.get("status") in ("sent_1", "sent_2", "replied"):
            raise HTTPException(400, "该客户开发信已发出，为保持发件记录准确请勿覆盖正文")
        p_row = conn.execute("SELECT * FROM products WHERE id = ?", (lead.get("product_id") or 1,)).fetchone()
        prod = row_to_dict(p_row) if p_row else get_active_product()

    ai_res = await evaluate_and_write_outreach(lead, prod)
    new_subj = (ai_res.get("subject") or "").strip()
    new_body = (ai_res.get("body_foreign") or "").strip()
    if not new_subj or not new_body:
        raise HTTPException(400, f"AI 重新生成正文为空（评估结论：{ai_res.get('grade_reason', '')}）")

    with get_conn() as conn:
        conn.execute(
            """
            UPDATE leads SET
                subject = ?, body_foreign = ?, subject_cn = ?, body_cn = ?,
                followup_body_foreign = ?, followup_body_cn = ?,
                outreach_angle = COALESCE(NULLIF(?, ''), outreach_angle)
            WHERE id = ?
            """,
            (
                new_subj,
                new_body,
                ai_res.get("subject_cn") or "",
                ai_res.get("body_cn") or "",
                ai_res.get("followup_body_foreign") or "",
                ai_res.get("followup_body_cn") or "",
                ai_res.get("outreach_angle") or "",
                lead_id,
            ),
        )
        updated = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
    return {"ok": True, "lead": updated}


@app.post("/api/leads/{lead_id}/send_now")
async def api_send_lead_immediately(lead_id: int):
    async with _get_lead_lock(lead_id):
        with get_conn() as conn:
            lead = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
            if not lead:
                raise HTTPException(404, "客户不存在")
            if lead.get("status") in ("sent_1", "sent_2", "replied"):
                raise HTTPException(400, "这封开发信已经发出，不用重复提交")
            if not lead.get("email") or not lead.get("body_foreign"):
                raise HTTPException(400, "该客户尚无有效邮箱或开发信正文")
            inv_reason = get_invalid_email_reason(lead.get("email", ""))
            if inv_reason:
                raise HTTPException(400, f"没有发送：这是法务、隐私、官方或无效的邮箱（{inv_reason}）")
            pid = int(lead.get("product_id") or 0)
            acc = row_to_dict(
                conn.execute(
                    "SELECT * FROM mail_accounts WHERE enabled = 1 AND product_id IN (0, ?) ORDER BY CASE WHEN product_id = ? THEN 0 ELSE 1 END, sent_today ASC LIMIT 1",
                    (pid, pid),
                ).fetchone()
            )
        dup_reason = check_already_contacted_before_send(lead_id, lead.get("email", ""), lead.get("domain", ""), pid)
        if dup_reason:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE leads SET status = 'filtered', grade = 'C', grade_reason = ? WHERE id = ?",
                    (f"防重熔断：{dup_reason}", lead_id),
                )
            raise HTTPException(400, f"没有发送：{dup_reason}")
        if not acc:
            raise HTTPException(400, "还没有可用的发信邮箱，请先到「系统设置」添加")

        if not claim_lead_send(lead_id, acc["id"], "first"):
            raise HTTPException(409, "这封信正在发送中，请稍后刷新查看结果")
        try:
            msg_id = await send_email_via_account(
                acc,
                to_email=lead["email"],
                subject=lead["subject"],
                body_text=lead["body_foreign"],
                before_transmit=lambda mid: mark_lead_transmitting(lead_id, mid),
            )
        except SendUncertainError as exc:
            record_lead_sent(lead, acc, "first", exc.msg_id, lead["subject"])
            add_log("发信核对", f"向 {lead['company_name']} 发信时连接中断，对方很可能已收到，已按「已发送」登记", "warn")
            raise HTTPException(502, "发送途中连接中断，对方很可能已收到，已按「已发送」登记；请到邮箱的「已发送」里核对，不要重复发送")
        except Exception as exc:
            release_lead_send(lead_id)
            raise HTTPException(500, f"发送失败: {exc}")
        record_lead_sent(lead, acc, "first", msg_id, lead["subject"])
        add_log("手动发信", f"用 {acc['email']} 给 {lead['company_name']} 发了开发信", "success")
        return {"ok": True, "via": acc["email"]}


def _xlsx_cell(val: Any) -> Any:
    """清掉 Excel 不允许的控制字符；以 = 开头的抓取文本加前缀，避免被当成公式执行"""
    if not isinstance(val, str):
        return val
    clean = ILLEGAL_CHARACTERS_RE.sub("", val)
    return "'" + clean if clean.startswith("=") else clean


@app.get("/api/leads/export")
async def api_export_leads_excel():
    prod = get_active_product()
    with get_conn() as conn:
        rows = rows_to_list(
            conn.execute(
                "SELECT * FROM leads WHERE product_id = ? AND (grade IN ('A', 'B') OR status = 'replied') ORDER BY CASE WHEN status = 'replied' THEN 0 ELSE 1 END, grade ASC, score DESC",
                (prod["id"],),
            ).fetchall()
        )

    wb = openpyxl.Workbook()
    ws = wb.active
    # 工作表名与文件名都不能含 / \\ : * ? [ ] 等字符，工作表名最长 31 字
    safe_name = re.sub(r'[\\/:*?"<>|\[\]\x00-\x1f]+', " ", prod.get("name") or "").strip(" '") or "产品"
    ws.title = f"{safe_name[:26]}精准客户池"

    headers = [
        "客户等级", "回信人工复评", "评分", "公司名称", "国家", "母语语种", "官方网站",
        "有效邮箱", "邮箱角色", "电话 / WhatsApp", "负责人",
        "AI背调分级原因", "跟进状态", "开发信标题", "跟进备注", "创建时间",
    ]
    ws.append(headers)

    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    status_map = {
        "queued": "排队待发",
        "standby_b": "B级备选",
        "sent_1": "已发第1封",
        "sent_2": "已发跟进信",
        "replied": "客户已回信",
    }
    tier_map = {"S": "S级·大单重点", "A": "A级·高意向", "B": "B级·普通跟进", "C": "C级·暂缓归档"}
    role_map = {"buyer": "采购/决策人", "colleague": "销售/同事(求引荐)", "general": "公司总机"}

    for r in rows:
        ws.append(
            [_xlsx_cell(v) for v in (
                f"{r.get('grade', '')}级",
                tier_map.get(r.get("manual_tier", ""), "未复评"),
                r.get("score", 0),
                r.get("company_name", ""),
                r.get("country", ""),
                r.get("language", ""),
                r.get("website", ""),
                r.get("email", ""),
                role_map.get(r.get("email_role", ""), "公用邮箱"),
                r.get("phone_whatsapp", ""),
                r.get("contact_person", ""),
                r.get("grade_reason", ""),
                status_map.get(r.get("status", ""), r.get("status", "")),
                r.get("subject", ""),
                r.get("manual_note", ""),
                r.get("created_at", ""),
            )]
        )

    for col in ws.columns:
        max_len = max(len(str(c.value or "")) for c in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 12), 45)

    fname = f"{safe_name[:60]}_客户名单_{today_str()}.xlsx"
    save_path = get_exports_dir() / fname
    wb.save(str(save_path))

    buf = io.BytesIO(save_path.read_bytes())
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="leads_{today_str()}.xlsx"'},
    )


# ==================== 6. 发件记录流水 & 客户回信收件箱与人工介入回复 ====================

@app.get("/api/sent_logs")
async def api_list_sent_logs(
    request: Request,
    response: Response,
    account_id: int = Query(0),
    q: str = Query(""),
):
    prod = get_active_product()
    pid = int(prod.get("id") or 1)
    # 列表仅返回轻量摘要字段（点击某条再按需拉取正文），单次响应缩小 80 倍！
    sql = """
        SELECT msg.id, msg.lead_id, msg.account_id, msg.direction, msg.sender, msg.recipient,
               msg.subject, msg.attachments_json, msg.created_at,
               l.company_name, l.country, l.language, l.website, l.grade, l.status AS lead_status,
               l.outreach_angle,
               COALESCE(ma.sender_person_name, '') AS sender_person_name
        FROM messages msg
        JOIN leads l ON msg.lead_id = l.id
        LEFT JOIN mail_accounts ma ON msg.account_id = ma.id
        WHERE msg.direction = 'outbound' AND l.product_id = ?
    """
    params: List[Any] = [pid]
    if account_id > 0:
        sql += " AND msg.account_id = ?"
        params.append(account_id)
    if q.strip():
        like = f"%{q.strip()}%"
        sql += " AND (l.company_name LIKE ? OR msg.sender LIKE ? OR msg.recipient LIKE ? OR msg.subject LIKE ?)"
        params.extend([like, like, like, like])
    sql += " ORDER BY msg.id DESC LIMIT 300"

    with get_conn() as conn:
        records = rows_to_list(conn.execute(sql, params).fetchall())
        accounts = rows_to_list(
            conn.execute(
                "SELECT id, email, sender_person_name, sent_today, daily_limit, enabled FROM mail_accounts WHERE product_id IN (0, ?) ORDER BY id ASC",
                (pid,),
            ).fetchall()
        )
    payload = {"records": records, "accounts": accounts}
    etag = '"' + hashlib.md5(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest() + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return payload


@app.get("/api/sent_logs/{msg_id}")
async def api_get_sent_log_detail(msg_id: int):
    """按需拉取单封已发开发信的完整外语原文与中文翻译"""
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT msg.*,
                   l.company_name, l.country, l.language, l.website, l.grade, l.status AS lead_status,
                   l.grade_reason, l.outreach_angle,
                   COALESCE(ma.sender_person_name, '') AS sender_person_name
            FROM messages msg
            JOIN leads l ON msg.lead_id = l.id
            LEFT JOIN mail_accounts ma ON msg.account_id = ma.id
            WHERE msg.id = ?
            """,
            (msg_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "发件记录不存在")
    return {"record": row_to_dict(row)}


@app.get("/api/inbox")
async def api_list_inbox(request: Request, response: Response):
    need_sql = _need_reply_sql("l")
    with get_conn() as conn:
        leads = rows_to_list(
            conn.execute(
                f"""
                SELECT {_LEAD_LIST_COLS},
                       m.email AS via_account_email, m.sender_person_name AS via_person_name,
                       p.name AS product_line_name, p.catalog_pdf_name,
                       (CASE WHEN {need_sql} THEN 1 ELSE 0 END) AS need_reply
                FROM leads l
                LEFT JOIN mail_accounts m ON l.assigned_account_id = m.id
                LEFT JOIN products p ON l.product_id = p.id
                WHERE l.status = 'replied'
                ORDER BY need_reply DESC, l.replied_at DESC, l.id DESC
                """
            ).fetchall()
        )
        verify_rows = rows_to_list(
            conn.execute(
                f"""
                SELECT v.id, v.lead_id, v.sender, v.subject, v.body_original, v.created_at,
                       l.company_name, l.country, l.grade, COALESCE(ma.email, '') AS via_account_email
                {_PENDING_VERIFY_FROM}
                ORDER BY v.id DESC
                """
            ).fetchall()
        )
    for v in verify_rows:
        v["can_reply"] = bool(v["via_account_email"]) and "verify#" in (v["subject"] or "").lower()
    pending_cnt = sum(1 for x in leads if int(x.get("need_reply") or 0) == 1)
    handled_cnt = len(leads) - pending_cnt
    payload = {"threads": leads, "pending_count": pending_cnt, "handled_count": handled_cnt, "verify": verify_rows}
    etag = '"' + hashlib.md5(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest() + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return payload


@app.post("/api/inbox/{lead_id}/mark_handled")
async def api_mark_inbox_handled(lead_id: int, req: MarkHandledReq):
    val = 1 if req.handled else 0
    with get_conn() as conn:
        row = conn.execute("SELECT id, company_name FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if not row:
            raise HTTPException(404, "会话不存在")
        conn.execute(
            "UPDATE leads SET reply_handled = ?, unread_reply = CASE WHEN ? = 1 THEN 0 ELSE unread_reply END WHERE id = ?",
            (val, val, lead_id),
        )
    return {"ok": True, "handled": req.handled}


def _mark_verify_done(conn, lead_id: int) -> None:
    conn.execute(f"UPDATE messages SET intent = 'verify_done' WHERE lead_id = ? AND {_IS_VERIFY_SQL.format(a='messages')}", (lead_id,))


def _load_verify_message(conn, msg_id: int) -> Dict[str, Any]:
    msg = row_to_dict(
        conn.execute(f"SELECT * FROM messages WHERE id = ? AND {_IS_VERIFY_SQL.format(a='messages')}", (msg_id,)).fetchone()
    )
    if not msg:
        raise HTTPException(404, "这封验证邮件已处理过，请刷新列表")
    return msg


@app.post("/api/inbox/verify/{msg_id}/reply")
async def api_reply_verification(msg_id: int):
    """人工点击后，用收到验证邮件的那个邮箱原样回复（标题里的 verify# 编号不能改），让对方系统放行我方来信"""
    with get_conn() as conn:
        lead_id = _load_verify_message(conn, msg_id)["lead_id"]
    async with _get_lead_lock(lead_id):
        with get_conn() as conn:
            msg = _load_verify_message(conn, msg_id)  # 排队等锁期间可能已被另一次点击处理
            acc = row_to_dict(conn.execute("SELECT * FROM mail_accounts WHERE id = ?", (msg["account_id"],)).fetchone())
            company = conn.execute("SELECT company_name FROM leads WHERE id = ?", (lead_id,)).fetchone()["company_name"]
        if "verify#" not in (msg["subject"] or "").lower():
            raise HTTPException(400, "这封邮件要点信里的链接才能验证，请到邮箱里打开原信处理")
        if not acc:
            raise HTTPException(400, "收到这封验证邮件的邮箱已从系统删除，请到该邮箱里直接回复")
        subj = msg["subject"] if msg["subject"].lower().startswith("re:") else f"Re: {msg['subject']}"
        person = (acc.get("sender_person_name") or "").strip()
        if not person or person.lower() == "auto":
            person = derive_sender_person_from_email(acc["email"])
        body = f"Hello,\n\nThis is {person}. I confirm that I sent the original message to you.\n\nBest regards,\n{person}"
        try:
            sent_id = await send_email_via_account(
                acc, to_email=msg["sender"], subject=subj, body_text=body, in_reply_to=msg["message_id_header"] or ""
            )
        except SendUncertainError:
            raise HTTPException(502, "发送途中连接中断，对方可能已经收到。请到邮箱的「已发送」里核对，没有再重发")
        except Exception as exc:
            raise HTTPException(500, f"验证回复发送失败: {exc}")
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO messages (lead_id, account_id, direction, sender, recipient, subject, body_original, body_cn, intent, message_id_header, created_at)
                VALUES (?, ?, 'outbound', ?, ?, ?, ?, '（回复对方邮箱的真人验证）', 'verify_reply', ?, ?)
                """,
                (lead_id, acc["id"], acc["email"], msg["sender"], subj, body, sent_id, now_str()),
            )
            _mark_verify_done(conn, lead_id)
    add_log("真人验证", f"已用 {acc['email']} 回复 {company} ({msg['sender']}) 的真人验证，等对方系统放行", "success")
    return {"ok": True, "via": acc["email"]}


@app.post("/api/inbox/verify/{msg_id}/done")
async def api_dismiss_verification(msg_id: int):
    with get_conn() as conn:
        _mark_verify_done(conn, _load_verify_message(conn, msg_id)["lead_id"])
    return {"ok": True}


def _needs_chinese_translation(body_orig: str, body_cn: str) -> bool:
    """判断客户来信是否缺失有效中文翻译（兼容历史上因网络波动把外语原文直接塞进 body_cn 的旧记录）"""
    orig = (body_orig or "").strip()
    if len(orig) < 8:
        return False
    # 若原文自身已经是中文为主，则无需再译
    if len(re.findall(r"[\u4e00-\u9fff]", orig)) >= 10:
        return False
    cn = (body_cn or "").strip()
    if not cn:
        return True
    if len(re.findall(r"[\u4e00-\u9fff]", cn)) < 4:
        return True
    return False


@app.get("/api/inbox/{lead_id}/thread")
async def api_get_thread(lead_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE leads SET unread_reply = 0 WHERE id = ?", (lead_id,))
        lead = row_to_dict(
            conn.execute(
                f"""
                SELECT l.*, m.email AS via_account_email, m.sender_person_name AS via_person_name,
                       p.name AS product_line_name, p.catalog_pdf_name, p.catalog_pdf_path, p.catalogs_json,
                       (CASE WHEN {_need_reply_sql('l')} THEN 1 ELSE 0 END) AS need_reply
                FROM leads l
                LEFT JOIN mail_accounts m ON l.assigned_account_id = m.id
                LEFT JOIN products p ON l.product_id = p.id
                WHERE l.id = ?
                """,
                (lead_id,),
            ).fetchone()
        )
        if not lead:
            raise HTTPException(404, "会话不存在")
        via_email = (lead.get("via_account_email") or "").strip()
        via_person = (lead.get("via_person_name") or "").strip()
        if (not via_person or via_person.lower() == "auto") and via_email:
            via_person = derive_sender_person_from_email(via_email)
        if not via_person:
            via_person = "Jay"
        lead["via_person_name"] = via_person
        entries = catalogs.list_catalogs(lead)
        picked, exact = catalogs.pick_catalog(entries, lead)
        for k in ("catalogs_json", "catalog_pdf_path"):
            lead.pop(k, None)
        lead["catalogs"] = [catalogs.public_view(c) for c in entries]
        lead["catalog_pick"] = {
            "id": picked["id"] if picked else "", "exact": exact,
            "wanted": catalogs.lang_name(catalogs.wanted_lang(lead)),
        }

        msgs = rows_to_list(
            conn.execute("SELECT * FROM messages WHERE lead_id = ? ORDER BY id ASC", (lead_id,)).fetchall()
        )
    # 自动去重历史上因无 Message-ID 重复入库的相同 inbound 记录，避免会话被撑爆成几百条
    dedup_msgs: List[Dict[str, Any]] = []
    seen_in_keys = set()
    for m in msgs:
        if m.get("direction") == "inbound":
            k = (
                (m.get("sender") or "").strip().lower(),
                (m.get("subject") or "").strip(),
                (m.get("body_original") or "").strip()[:180],
            )
            if k in seen_in_keys:
                continue
            seen_in_keys.add(k)
        dedup_msgs.append(m)
    msgs = dedup_msgs

    if via_person.lower() != "jay":
        for m in msgs:
            if m.get("ai_draft_reply") and re.search(r"(?m)^Jay\s*\|", m["ai_draft_reply"]):
                m["ai_draft_reply"] = re.sub(r"(?m)^Jay\s*\|", f"{via_person} |", m["ai_draft_reply"])
    for m in msgs:
        if m.get("direction") == "inbound" and (m.get("intent") or "") not in ("bounce", "auto_ack"):
            m["needs_translation"] = _needs_chinese_translation(m.get("body_original", ""), m.get("body_cn", ""))
        else:
            m["needs_translation"] = False
    return {"lead": lead, "messages": msgs}


@app.post("/api/inbox/message/{msg_id}/retranslate")
async def api_retranslate_inbound_message(msg_id: int):
    """重新翻译单条客户来信（自动修复历史上因瞬时超时未译成中文的来信），并持久化回写数据库"""
    with get_conn() as conn:
        msg = row_to_dict(conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone())
        if not msg:
            raise HTTPException(404, "消息不存在")
        lead = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (msg["lead_id"],)).fetchone()) or {}

    orig = (msg.get("body_original") or "").strip()
    if not orig:
        raise HTTPException(400, "该邮件正文为空，无法翻译")

    try:
        res = await translate_foreign_to_chinese(orig[:3500], lead)
        cn_text = (res.get("chinese_text") or "").strip()
    except Exception as exc:
        raise HTTPException(500, f"重新翻译失败: {exc}")

    if not cn_text:
        raise HTTPException(500, "AI 未返回有效译文，请稍后重试")

    with get_conn() as conn:
        conn.execute("UPDATE messages SET body_cn = ? WHERE id = ?", (cn_text, msg_id))
    return {"ok": True, "msg_id": msg_id, "body_cn": cn_text}


@app.post("/api/inbox/poll_now")
async def api_poll_inbox_now(deep: int = Query(1)):
    count = await worker.poll_all_inboxes_once(deep_scan=bool(deep))
    bounces = int(getattr(worker, "last_poll_bounces", 0) or 0)
    return {"ok": True, "new_replies": count, "new_bounces": bounces, "failed_accounts": worker.last_poll_failed}


@app.post("/api/inbox/{lead_id}/translate")
async def api_translate_reply(lead_id: int, req: TranslateReq):
    with get_conn() as conn:
        lead = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
        if not lead:
            raise HTTPException(404, "客户不存在")
        prod = row_to_dict(conn.execute("SELECT * FROM products WHERE id = ?", (lead["product_id"],)).fetchone())
        acc = row_to_dict(conn.execute("SELECT * FROM mail_accounts WHERE id = ?", (lead.get("assigned_account_id") or 0,)).fetchone())
    if not prod:
        prod = get_active_product()

    if req.direction == "to_cn":
        ftext = (req.foreign_text or "").strip()
        if not ftext:
            raise HTTPException(400, "外语回复框内容为空")
        try:
            res = await translate_foreign_to_chinese(ftext, lead)
            cn_txt = (res.get("chinese_text") or "").strip()
            if cn_txt:
                with get_conn() as conn:
                    last_in = conn.execute(
                        "SELECT id FROM messages WHERE lead_id = ? AND direction = 'inbound' ORDER BY id DESC LIMIT 1",
                        (lead_id,),
                    ).fetchone()
                    if last_in:
                        conn.execute("UPDATE messages SET ai_draft_reply_cn = ? WHERE id = ?", (cn_txt, last_in["id"]))
            return {"ok": True, "chinese_text": cn_txt}
        except Exception as exc:
            raise HTTPException(500, f"翻译成中文失败: {exc}")

    if not req.chinese_text.strip():
        raise HTTPException(400, "请先在左侧中文框中写下中文回复大意")

    person_name = (acc.get("sender_person_name") if acc else "") or ""
    person_name = person_name.strip()
    if (not person_name or person_name.lower() == "auto") and acc and acc.get("email"):
        person_name = derive_sender_person_from_email(acc["email"])
    if not person_name:
        person_name = "Jay"

    try:
        res = await translate_chinese_to_customer_lang(
            req.chinese_text.strip(), lead, prod, sender_person_name=person_name, live_mode=req.live_mode
        )
        return {"ok": True, **res}
    except Exception as exc:
        raise HTTPException(500, f"翻译失败: {exc}")


class BuyerPitchReq(BaseModel):
    buyer_email: str
    buyer_name: str = ""


@app.post("/api/inbox/{lead_id}/generate_buyer_pitch")
async def api_generate_buyer_pitch(lead_id: int, req: BuyerPitchReq):
    """根据客户转介绍提供的新采购邮箱，专项生成面向新采购决策人的全新标题、外语开发信与中文对照"""
    buyer_em = (req.buyer_email or "").strip()
    if not buyer_em or "@" not in buyer_em:
        raise HTTPException(400, "请先填写有效的采购收件人邮箱")

    with get_conn() as conn:
        lead = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
        if not lead:
            raise HTTPException(404, "客户不存在")
        prod = row_to_dict(conn.execute("SELECT * FROM products WHERE id = ?", (lead["product_id"],)).fetchone()) or get_active_product()
        acc = row_to_dict(conn.execute("SELECT * FROM mail_accounts WHERE id = ?", (lead.get("assigned_account_id") or 0,)).fetchone())
        last_in = row_to_dict(
            conn.execute(
                "SELECT * FROM messages WHERE lead_id = ? AND direction = 'inbound' ORDER BY id DESC LIMIT 1",
                (lead_id,),
            ).fetchone()
        )

    person_name = (acc.get("sender_person_name") or "").strip() if acc else ""
    if (not person_name or person_name.lower() == "auto") and acc and acc.get("email"):
        person_name = derive_sender_person_from_email(acc["email"])
    if not person_name:
        person_name = "Jay"

    buyer_name_hint = (req.buyer_name or "").strip() or ((last_in.get("extracted_referral_name") or "").strip() if last_in else "")
    referrer_em = (last_in.get("sender") or "") if last_in else (lead.get("email") or "")
    inbound_txt = (last_in.get("body_original") or "") if last_in else ""

    try:
        res = await generate_referral_buyer_pitch(
            lead=lead,
            product=prod,
            buyer_email=buyer_em,
            buyer_name=buyer_name_hint,
            referrer_email=referrer_em,
            inbound_text=inbound_txt,
            sender_person_name=person_name,
        )
    except Exception as exc:
        raise HTTPException(500, f"生成新采购话术失败: {exc}")

    new_subj = (res.get("subject") or "").strip()
    new_body = (res.get("body_foreign") or "").strip()
    new_cn = (res.get("body_cn") or "").strip()
    det_name = (res.get("detected_buyer_name") or buyer_name_hint or "").strip()

    if last_in and last_in.get("id"):
        with get_conn() as conn:
            conn.execute(
                """
                UPDATE messages SET
                    extracted_referral_email = ?,
                    extracted_referral_name = ?,
                    ai_draft_subject = ?,
                    ai_draft_reply = ?,
                    ai_draft_reply_cn = ?
                WHERE id = ?
                """,
                (buyer_em, det_name, new_subj, new_body, new_cn, last_in["id"]),
            )

    add_log("改写回信", f"{lead['company_name']} 介绍了采购 {buyer_em}，已按新收件人改写", "success")
    return {
        "ok": True,
        "buyer_email": buyer_em,
        "buyer_name": det_name,
        "subject": new_subj,
        "subject_cn": (res.get("subject_cn") or "").strip(),
        "body_foreign": new_body,
        "body_cn": new_cn,
    }


# ---- 回复附件：选好文件就先单独上传，点发送时只带编号，页面才能显示真实进度 ----
REPLY_UPLOAD_MAX_MB = 50
_REPLY_UPLOAD_KEEP_SECONDS = 24 * 3600


def _reply_upload_root() -> Path:
    return get_data_dir() / "upload_tmp"


def _safe_attachment_name(raw: str) -> str:
    """只留文件名本身，换掉各系统不允许的字符；按 UTF-8 最长 180 字节截断并保留扩展名"""
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", (raw or "")[:1000].replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")
    suffix = Path(name).suffix[:20]
    stem = name[: len(name) - len(Path(name).suffix)]
    while len((stem + suffix).encode("utf-8", "ignore")) > 180:
        stem = stem[:-1]
    return stem + suffix


def _prune_reply_uploads(root: Path) -> None:
    """清掉一天前上传、却一直没有发出的附件"""
    if not root.is_dir():
        return
    cutoff = time.time() - _REPLY_UPLOAD_KEEP_SECONDS
    for fp in root.iterdir():
        try:
            if fp.stat().st_mtime < cutoff:
                shutil.rmtree(fp, ignore_errors=True) if fp.is_dir() else fp.unlink()
        except OSError:
            continue


def _find_reply_upload(upload_id: str) -> Optional[Path]:
    if not re.fullmatch(r"[0-9a-f]{32}", upload_id or ""):
        return None
    folder = _reply_upload_root() / upload_id
    return next((fp for fp in folder.iterdir() if fp.is_file()), None) if folder.is_dir() else None


async def _receive_upload(request: Request) -> Optional[Tuple[Path, str, int]]:
    """把请求体边收边写到临时文件，返回（临时文件, 文件名, 字节数）；用户中途取消返回 None，不留半个文件"""
    name = _safe_attachment_name(unquote(request.headers.get("x-file-name", "")))
    if not name:
        raise HTTPException(400, "没有收到文件名，请重新选择文件")
    root = _reply_upload_root()
    root.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(_prune_reply_uploads, root)
    part = root / f"{secrets.token_hex(16)}.part"
    size = 0
    done = False
    try:
        with part.open("wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > REPLY_UPLOAD_MAX_MB * 1024 * 1024:
                    raise HTTPException(413, f"单个文件不能超过 {REPLY_UPLOAD_MAX_MB}MB")
                if chunk:
                    await asyncio.to_thread(fh.write, chunk)
        if size == 0:
            raise HTTPException(400, "这个文件是空的，请换一个")
        done = True
    except ClientDisconnect:
        return None
    finally:
        if not done:
            part.unlink(missing_ok=True)
    return part, name, size


@app.post("/api/reply_uploads")
async def api_upload_reply_attachment(request: Request):
    """回复附件先单独上传，全部收完才返回编号"""
    got = await _receive_upload(request)
    if got is None:
        return Response(status_code=204)  # 用户取消或断网，对方已收不到应答
    part, name, size = got
    folder = part.with_suffix("")
    folder.mkdir()
    part.replace(folder / name)
    return {"id": folder.name, "name": name, "size": size}


@app.delete("/api/reply_uploads/{upload_id}")
async def api_drop_reply_attachment(upload_id: str):
    fp = _find_reply_upload(upload_id)
    if fp is not None:
        await asyncio.to_thread(shutil.rmtree, fp.parent, True)
    return {"ok": True}


@app.post("/api/inbox/{lead_id}/reply")
async def api_send_manual_reply(
    lead_id: int,
    to_email: str = Form(...),
    cc_emails: str = Form(""),
    subject: str = Form(...),
    body_text: str = Form(...),
    body_cn: str = Form(""),
    use_default_catalog: str = Form("0"),
    catalog_id: str = Form(""),
    attachment: Optional[UploadFile] = File(None),
    attachments: List[UploadFile] = File(default=[]),
    uploaded_ids: str = Form(""),
):
    to_list = parse_email_address_list(to_email)
    if not to_list:
        raise HTTPException(400, "收件人邮箱格式无效，请检查后重试")
    raw_cc = (cc_emails or "").strip()
    cc_list = parse_email_address_list(raw_cc) if raw_cc else []
    if raw_cc and not cc_list:
        raise HTTPException(400, "抄送邮箱格式无效，请填写正确的邮箱地址（多个可用逗号或分号分隔）")
    to_lower_set = {x.lower() for x in to_list}
    cc_list = [c for c in cc_list if c.lower() not in to_lower_set]

    async with _get_lead_lock(lead_id):
        with get_conn() as conn:
            lead = row_to_dict(conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
            if not lead:
                raise HTTPException(404, "客户不存在")
            prod = row_to_dict(conn.execute("SELECT * FROM products WHERE id = ?", (lead["product_id"],)).fetchone()) or {}
            acc_id = int(lead.get("assigned_account_id") or 0)
            if acc_id > 0:
                acc = row_to_dict(conn.execute("SELECT * FROM mail_accounts WHERE id = ?", (acc_id,)).fetchone())
            else:
                acc = row_to_dict(conn.execute("SELECT * FROM mail_accounts WHERE enabled = 1 LIMIT 1").fetchone())

            last_in = conn.execute(
                "SELECT sender, message_id_header FROM messages WHERE lead_id = ? AND direction = 'inbound' AND COALESCE(intent, '') NOT IN ('verify', 'verify_done') ORDER BY id DESC LIMIT 1",
                (lead_id,),
            ).fetchone()

        if not acc:
            raise HTTPException(400, "未找到可用的发信邮箱账号")

        att_paths: List[Any] = []
        att_names: List[str] = []
        seen_att_names = set()
        total_att_bytes = 0

        # 1. 产品图册：页面指定了哪本就发哪本；旧版页面只会说「带图册」，这时按客户语言挑
        chosen = None
        if catalog_id.strip():
            chosen = next((c for c in catalogs.list_catalogs(prod) if c["id"] == catalog_id.strip()), None)
            if chosen is None or catalogs.catalog_path(chosen) is None:
                raise HTTPException(400, "选的那本图册已经不在了，邮件没有发出。请重新打开这个会话，再选一本")
        elif use_default_catalog == "1":
            chosen = catalogs.pick_catalog(catalogs.list_catalogs(prod), lead)[0]
        if chosen:
            cat_p = catalogs.catalog_path(chosen)
            if cat_p is not None:
                cname = chosen["name"]
                att_paths.append((cat_p, cname))
                att_names.append(cname)
                seen_att_names.add(cname.lower())
                total_att_bytes += cat_p.stat().st_size

        # 2. 合并全部手动上传的附件（支持单文件 attachment 与多文件 attachments）
        manual_uploads: List[UploadFile] = []
        if attachment and attachment.filename:
            manual_uploads.append(attachment)
        for up in attachments or []:
            if up and up.filename:
                manual_uploads.append(up)

        lead_att_dir = get_attachments_dir() / str(lead_id)
        lead_att_dir.mkdir(parents=True, exist_ok=True)
        for up in manual_uploads:
            safe_name = Path(up.filename).name
            if not safe_name:
                continue
            raw_b = await up.read()
            if not raw_b:
                continue
            target_p = lead_att_dir / safe_name
            target_p.write_bytes(raw_b)
            if safe_name.lower() not in seen_att_names:
                att_paths.append((target_p, safe_name))
                att_names.append(safe_name)
                seen_att_names.add(safe_name.lower())
                total_att_bytes += len(raw_b)

        # 3. 已提前上传好的附件。发出后立即移走，所以同一批附件不会因为重复点击再发一次
        uploaded: List[Tuple[Path, str]] = []
        for uid in dict.fromkeys(x.strip() for x in uploaded_ids.split(",") if x.strip()):
            fp = _find_reply_upload(uid)
            if fp is None:
                raise HTTPException(400, "有附件已经失效，可能已随上一封回复发出。请先看看这里有没有那封回复，没有再重新添加附件")
            fname, n = fp.name, 2
            while fname.lower() in seen_att_names:
                fname, n = f"{fp.stem} ({n}){fp.suffix}", n + 1
            seen_att_names.add(fname.lower())
            uploaded.append((fp, fname))
            att_paths.append((fp, fname))
            att_names.append(fname)
            total_att_bytes += fp.stat().st_size

        last_in_sender = ((last_in["sender"] if last_in else "") or "").strip().lower()
        orig_lead_email = (lead.get("email") or "").strip().lower()
        # 若收件人是客户转介绍的新采购邮箱（与刚才回信的业务员/客服及原联系邮箱均不同），作为全新直达采购邮件发送：不强加 Re:，也不挂旧客服线程 In-Reply-To！
        is_new_referral_recipient = bool(to_lower_set) and (last_in_sender not in to_lower_set) and (orig_lead_email not in to_lower_set)
        if is_new_referral_recipient:
            reply_hdr = ""
            subj = subject.strip()
        else:
            reply_hdr = last_in["message_id_header"] if (last_in and last_in["message_id_header"]) else (lead.get("first_message_id") or "")
            subj = subject.strip()
            if not subj.lower().startswith("re:"):
                subj = f"Re: {subj}"

        refused: List[str] = []
        try:
            msg_id = await send_email_via_account(
                acc,
                to_email=", ".join(to_list),
                subject=subj,
                body_text=body_text,
                in_reply_to=reply_hdr,
                attachment_paths=att_paths,
                cc_emails=cc_list,
                refused_out=refused,
            )
        except SendUncertainError:
            raise HTTPException(502, "发送途中连接中断，客户可能已经收到这封回复。请先到邮箱的「已发送」里核对，确认没有再重发")
        except Exception as exc:
            raise HTTPException(500, f"回复邮件发送失败: {exc}")

        for fp, fname in uploaded:
            try:
                fp.replace(lead_att_dir / fname)
            except OSError as exc:
                add_log("附件存档", f"附件 {fname} 已随信发出，但没能存档：{exc}", "warn")
            await asyncio.to_thread(shutil.rmtree, fp.parent, True)

        recipient_display = ", ".join(to_list) + (f" (抄送: {', '.join(cc_list)})" if cc_list else "")
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO messages (
                    lead_id, account_id, direction, sender, recipient,
                    subject, body_original, body_cn, attachments_json, message_id_header, created_at
                ) VALUES (?, ?, 'outbound', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lead_id, acc["id"], acc["email"], recipient_display,
                    subj, render_account_placeholders(body_text, acc), body_cn.strip(), json.dumps(att_names, ensure_ascii=False), msg_id, now_str(),
                ),
            )
            conn.execute(
                "UPDATE leads SET reply_handled = 1, unread_reply = 0, last_sent_at = ? WHERE id = ?",
                (now_str(), lead_id),
            )
        cc_log = f"，抄送 {'、'.join(cc_list)}" if cc_list else ""
        att_mb = round(total_att_bytes / (1024 * 1024), 2) if total_att_bytes > 0 else 0.0
        att_log = f"，附件 {'、'.join(att_names)}（{att_mb}MB）" if att_names else ""
        add_log("人工回复", f"已用 {acc['email']} 回复 {lead['company_name']}{cc_log}{att_log}", "success")
        size_warn = ""
        if att_mb >= 8.0:
            size_warn = f"这次附件共 {att_mb}MB，发送时会变成约 {round(att_mb * 1.33, 1)}MB。有些海外邮箱单封上限是 10MB，图册最好压到 5MB 以内"
            add_log("附件提醒", size_warn, "warn")
        return {"ok": True, "via": acc["email"], "cc": cc_list, "attachments": att_names, "attachment_mb": att_mb, "size_warning": size_warn, "refused": refused}


# ==================== 7. 多邮箱池、系统设置与在线更新 ====================

@app.get("/api/accounts")
async def api_list_accounts():
    reset_daily_counters_if_needed()
    with get_conn() as conn:
        rows = rows_to_list(
            conn.execute(
                """
                SELECT m.*, COALESCE(p.name, '全部产品通用') AS product_name
                FROM mail_accounts m
                LEFT JOIN products p ON m.product_id = p.id
                ORDER BY m.id ASC
                """
            ).fetchall()
        )
        yday_stats = _compute_yesterday_account_stats(conn)
    for r in rows:
        r.pop("app_password", None)
        yd = yday_stats.get(int(r["id"]), {})
        r["yesterday_sent"] = int(yd.get("yesterday_sent") or 0)
        r["yesterday_success"] = int(yd.get("yesterday_success") or 0)
        r["yesterday_bounced"] = int(yd.get("yesterday_bounced") or 0)
        r["yesterday_replied"] = int(yd.get("yesterday_replied") or 0)
    return {"accounts": rows}


def _resolve_brand_for_product(product_id: int) -> str:
    with get_conn() as conn:
        if product_id > 0:
            row = conn.execute("SELECT brand_name, name FROM products WHERE id = ?", (product_id,)).fetchone()
            if row:
                return (row["brand_name"] or row["name"] or "").strip()
    active = get_active_product()
    return (active.get("brand_name") or active.get("name") or "").strip()


@app.post("/api/accounts")
async def api_add_account(req: MailAccountReq):
    em = req.email.strip().lower()
    pwd = clean_app_password(req.app_password)
    if not em or "@" not in em or not pwd:
        raise HTTPException(400, "请填写有效的邮箱地址与密码/专用密码")

    raw_person = req.sender_person_name.strip()
    person = derive_sender_person_from_email(em) if (not raw_person or raw_person.lower() == "auto") else raw_person
    brand = _resolve_brand_for_product(req.product_id)
    disp = req.display_name.strip() or (f"{person} | {brand}" if brand else person)
    title = req.sender_title.strip() or "Export Manager"
    enc_pwd = encrypt_secret(pwd)

    smtp_h = req.smtp_host.strip() or "smtp.qiye.aliyun.com"
    imap_h = req.imap_host.strip() or "imap.qiye.aliyun.com"
    if em.endswith(("@gmail.com", "@googlemail.com")) and "aliyun" in smtp_h:
        smtp_h, imap_h = "smtp.gmail.com", "imap.gmail.com"

    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM mail_accounts WHERE email = ?", (em,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE mail_accounts SET
                    app_password = ?, display_name = ?, sender_person_name = ?, sender_title = ?,
                    product_id = ?, smtp_host = ?, smtp_port = ?, imap_host = ?, imap_port = ?,
                    daily_limit = ?, min_interval_min = ?, max_interval_min = ?, enabled = 1
                WHERE id = ?
                """,
                (
                    enc_pwd, disp, person, title, req.product_id,
                    smtp_h, req.smtp_port, imap_h, req.imap_port,
                    req.daily_limit, req.min_interval_min, req.max_interval_min, existing["id"],
                ),
            )
            acc_id = existing["id"]
            clear_account_cooldown(acc_id)  # 换了密码或服务器，立即恢复使用
        else:
            cur = conn.execute(
                """
                INSERT INTO mail_accounts (
                    email, app_password, display_name, sender_person_name, sender_title,
                    product_id, smtp_host, smtp_port, imap_host, imap_port,
                    daily_limit, min_interval_min, max_interval_min, sent_date, enabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    em, enc_pwd, disp, person, title,
                    req.product_id, smtp_h, req.smtp_port,
                    imap_h, req.imap_port,
                    req.daily_limit, req.min_interval_min, req.max_interval_min,
                    today_str(), req.enabled, now_str(),
                ),
            )
            acc_id = cur.lastrowid

    dom_hint = extract_custom_sender_domain(em)
    add_log(
        "发信邮箱",
        f"已保存 {em}，落款 {person}" + (f"，网址 {dom_hint}" if dom_hint else "") + f"，每天最多 {req.daily_limit} 封",
        "info",
    )
    return {"ok": True, "id": acc_id, "person": person, "display_name": disp}


@app.post("/api/accounts/batch")
async def api_batch_add_accounts(req: BatchMailAccountReq):
    lines = [ln.strip() for ln in (req.raw_lines or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        raise HTTPException(400, "请粘贴至少一行『邮箱 密码』记录")

    brand = _resolve_brand_for_product(req.product_id)
    title = req.sender_title.strip() or "Export Manager"
    smtp_h = req.smtp_host.strip() or "smtp.qiye.aliyun.com"
    imap_h = req.imap_host.strip() or "imap.qiye.aliyun.com"

    added = 0
    updated = 0
    skipped = 0
    imported_preview: List[str] = []

    with get_conn() as conn:
        for ln in lines:
            # 支持空格、Tab(Excel直接复制两列)、逗号、分号、竖线或冒号分隔
            parts = [p.strip() for p in re.split(r"[\t,;，；|]+|\s+", ln) if p.strip()]
            if len(parts) < 2 or "@" not in parts[0]:
                skipped += 1
                continue
            em = parts[0].lower()
            pwd = clean_app_password(parts[1])
            if not pwd:
                skipped += 1
                continue

            custom_person = " ".join(parts[2:]).strip() if len(parts) >= 3 else ""
            person = custom_person or derive_sender_person_from_email(em)
            disp = f"{person} | {brand}" if brand else person
            enc_pwd = encrypt_secret(pwd)

            cur_smtp, cur_imap = smtp_h, imap_h
            if em.endswith(("@gmail.com", "@googlemail.com")) and "aliyun" in cur_smtp:
                cur_smtp, cur_imap = "smtp.gmail.com", "imap.gmail.com"

            existing = conn.execute("SELECT id FROM mail_accounts WHERE email = ?", (em,)).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE mail_accounts SET
                        app_password = ?, display_name = ?, sender_person_name = ?, sender_title = ?,
                        product_id = ?, smtp_host = ?, smtp_port = ?, imap_host = ?, imap_port = ?,
                        daily_limit = ?, min_interval_min = ?, max_interval_min = ?, enabled = 1
                    WHERE id = ?
                    """,
                    (
                        enc_pwd, disp, person, title, req.product_id,
                        cur_smtp, req.smtp_port, cur_imap, req.imap_port,
                        req.daily_limit, req.min_interval_min, req.max_interval_min, existing["id"],
                    ),
                )
                clear_account_cooldown(existing["id"])
                updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO mail_accounts (
                        email, app_password, display_name, sender_person_name, sender_title,
                        product_id, smtp_host, smtp_port, imap_host, imap_port,
                        daily_limit, min_interval_min, max_interval_min, sent_date, enabled, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        em, enc_pwd, disp, person, title, req.product_id,
                        cur_smtp, req.smtp_port, cur_imap, req.imap_port,
                        req.daily_limit, req.min_interval_min, req.max_interval_min,
                        today_str(), now_str(),
                    ),
                )
                added += 1
            imported_preview.append(f"{em} → {person}")

    if added == 0 and updated == 0:
        raise HTTPException(400, "未能识别出有效的『邮箱 + 密码』行，请检查每行是否包含邮箱与密码（用空格或Tab隔开）")

    add_log(
        "发信邮箱",
        f"新增 {added} 个邮箱，更新 {updated} 个，落款已自动生成",
        "success",
    )
    return {
        "ok": True,
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "preview": imported_preview[:10],
    }


class SingleQuotaReq(BaseModel):
    daily_limit: int


@app.post("/api/accounts/{acc_id}/quota")
async def api_update_single_quota(acc_id: int, req: SingleQuotaReq):
    lim = max(1, min(100, int(req.daily_limit)))
    with get_conn() as conn:
        row = conn.execute("SELECT email FROM mail_accounts WHERE id = ?", (acc_id,)).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        conn.execute("UPDATE mail_accounts SET daily_limit = ? WHERE id = ?", (lim, acc_id))
        total_cap = conn.execute(
            "SELECT COALESCE(SUM(daily_limit), 0) AS c FROM mail_accounts WHERE enabled = 1"
        ).fetchone()["c"]
    add_log("发信上限", f"{row['email']} 每天最多 {lim} 封，全部邮箱合计 {total_cap} 封", "info")
    return {"ok": True, "email": row["email"], "daily_limit": lim, "total_daily_cap": int(total_cap)}


@app.post("/api/accounts/bulk_quota")
async def api_bulk_update_quota(req: BulkQuotaReq):
    lim = max(1, min(100, int(req.daily_limit)))
    min_i = max(3, min(120, int(req.min_interval_min)))
    max_i = max(min_i, min(180, int(req.max_interval_min)))
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE mail_accounts SET daily_limit = ?, min_interval_min = ?, max_interval_min = ?",
            (lim, min_i, max_i),
        )
        cnt = cur.rowcount or 0
        total_cap = conn.execute(
            "SELECT COALESCE(SUM(daily_limit), 0) AS c FROM mail_accounts WHERE enabled = 1"
        ).fetchone()["c"]
    add_log("发信上限", f"{cnt} 个邮箱改为每天最多 {lim} 封，间隔 {min_i}–{max_i} 分钟，合计每天 {total_cap} 封", "info")
    return {"ok": True, "updated": cnt, "total_daily_cap": int(total_cap)}


@app.post("/api/accounts/test_all")
async def api_test_all_accounts():
    with get_conn() as conn:
        accs = rows_to_list(conn.execute("SELECT * FROM mail_accounts WHERE enabled = 1 ORDER BY id ASC").fetchall())
    if not accs:
        raise HTTPException(400, "当前没有已启用的发信邮箱账号")

    sem = asyncio.Semaphore(2)
    ok_cnt = 0
    fail_cnt = 0

    async def _check_one(a: Dict[str, Any]):
        nonlocal ok_cnt, fail_cnt
        async with sem:
            ok, msg = await verify_mail_account(a)
            with get_conn() as c2:
                c2.execute(
                    "UPDATE mail_accounts SET status_note = ? WHERE id = ?",
                    ("连接正常" if ok else msg[:85], a["id"]),
                )
            if ok:
                clear_account_cooldown(a["id"])
                ok_cnt += 1
            else:
                fail_cnt += 1
            await asyncio.sleep(0.25)

    await asyncio.gather(*[_check_one(a) for a in accs])
    return {"ok": True, "ok_count": ok_cnt, "fail_count": fail_cnt, "total": len(accs)}


@app.post("/api/accounts/{acc_id}/toggle")
async def api_toggle_account(acc_id: int):
    with get_conn() as conn:
        row = conn.execute("SELECT enabled FROM mail_accounts WHERE id = ?", (acc_id,)).fetchone()
        if not row:
            raise HTTPException(404, "账号不存在")
        new_val = 0 if row["enabled"] == 1 else 1
        conn.execute("UPDATE mail_accounts SET enabled = ? WHERE id = ?", (new_val, acc_id))
    return {"ok": True, "enabled": new_val}


@app.delete("/api/accounts/{acc_id}")
async def api_delete_account(acc_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM mail_accounts WHERE id = ?", (acc_id,))
    return {"ok": True}


@app.post("/api/accounts/{acc_id}/test")
async def api_test_account(acc_id: int):
    with get_conn() as conn:
        acc = row_to_dict(conn.execute("SELECT * FROM mail_accounts WHERE id = ?", (acc_id,)).fetchone())
    if not acc:
        raise HTTPException(404, "账号不存在")
    ok, msg = await verify_mail_account(acc)
    with get_conn() as conn:
        conn.execute("UPDATE mail_accounts SET status_note = ? WHERE id = ?", ("连接正常" if ok else msg[:85], acc_id))
    if not ok:
        raise HTTPException(400, msg)
    clear_account_cooldown(acc_id)
    return {"ok": True, "message": msg}


@app.get("/api/settings")
async def api_get_settings():
    s = get_all_settings(masked_for_ui=True)
    return {"settings": s, "version_info": get_local_version_info()}


@app.post("/api/settings")
async def api_save_settings(payload: Dict[str, Any]):
    old_serper, old_gemini = get_setting("serper_api_key", ""), get_setting("gemini_api_key", "")
    update_settings(payload)
    worker.on_settings_saved(
        serper_changed=get_setting("serper_api_key", "") != old_serper,
        gemini_changed=get_setting("gemini_api_key", "") != old_gemini,
    )
    reset_cached_route()
    reset_billing_circuit_breaker()
    worker.sync_sleep_prevention()
    add_log("系统设置", "设置已保存", "info")
    return {"ok": True}


@app.post("/api/settings/test_gemini")
async def api_test_gemini_connection(req: GeminiTestReq):
    raw_key = (req.gemini_api_key or "").strip()
    if not raw_key or is_masked_placeholder(raw_key):
        raw_key = get_setting("gemini_api_key", "").strip()
    model_name = (req.primary_model or "").strip() or get_setting("primary_model", "gemini-4-hydrogen").strip()
    proxy_cfg = (req.gemini_proxy or "").strip()
    result = await diagnose_gemini_connection(raw_key, model_name=model_name, proxy_setting=proxy_cfg)
    return result


@app.post("/api/webhook/test")
async def api_test_webhook(req: WebhookTestReq):
    ok, msg = await send_webhook_notification(
        title="机器人连通性测试",
        company="Utilidades Brasil Ltda (测试示例)",
        country="巴西",
        intent_tag="索要塑料收纳箱与保鲜盒PDF目录",
        customer_email="compras@utilidades-example.com.br",
        body_cn="您好，请把贵司带轮塑料收纳箱和食品保鲜盒的PDF目录及整柜报价发给我们看看！",
        via_account="测试通道",
        webhook_url_override=req.webhook_url,
        webhook_type_override=req.webhook_type,
    )
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@app.get("/api/update/check")
async def api_check_update():
    return await check_for_updates()


@app.post("/api/update/apply")
async def api_apply_update(req: UpdateApplyReq):
    global _updating_in_progress
    if is_cloud_mode():
        raise HTTPException(403, "云端版由服务端统一升级，已关闭在线更新")
    _updating_in_progress = True
    ok, msg = await apply_online_update(req.download_zip_url)
    if not ok:
        _updating_in_progress = False
        raise HTTPException(400, msg)
    # 不写 .graceful_exit，触发 Windows 启动器自动在 0.3s 内用新版代码秒级重启后端！
    try:
        (get_data_dir() / ".graceful_exit").unlink(missing_ok=True)
    except Exception:
        pass
    asyncio.get_running_loop().call_later(0.6, lambda: os._exit(0))
    return {"ok": True, "message": msg}


@app.get("/favicon.ico", include_in_schema=False)
async def serve_favicon():
    ico_file = FRONTEND_DIR / "favicon.ico"
    if not ico_file.exists():
        ico_file = APP_ROOT / "app.ico"
    if ico_file.exists():
        return FileResponse(
            str(ico_file),
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    raise HTTPException(404)


@app.get("/", response_class=HTMLResponse)
async def serve_index(request: Request):
    index_file = FRONTEND_DIR / "index.html"
    raw_bytes = index_file.read_bytes()
    etag = '"' + hashlib.sha256(raw_bytes).hexdigest()[:20] + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return HTMLResponse(
        raw_bytes.decode("utf-8"),
        headers={
            "ETag": etag,
            "Cache-Control": "no-cache",
        },
    )


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")
