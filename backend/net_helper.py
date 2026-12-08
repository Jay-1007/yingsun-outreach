import importlib.util
import os
import socket
import ssl
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import certifi
import httpx

HAS_SOCKSIO = importlib.util.find_spec("socksio") is not None

# 国内 Windows / macOS 常见代理客户端本地默认端口（HTTP 优先，兼容性最强）
COMMON_LOCAL_HTTP_PORTS: Tuple[int, ...] = (
    7897,   # Clash Verge / Clash Verge Rev
    7890,   # Clash for Windows / Mihomo / ClashX
    10809,  # v2rayN 默认 HTTP 端口
    2080,   # NekoRay / NekoBox HTTP
    1080,   # Shadowrocket / SSR / 通用混合端口
    1081,   # 常见备用 HTTP 代理端口
    4780,   # 常见客户端默认端口
    33210,  # 常见桌面加速工具 HTTP 端口
    7891,   # Clash HTTP/SOCKS 混合备用端口
    7892,
    12334,  # Hiddify 默认本地端口
    10800,
    8888,
    8080,
)

COMMON_LOCAL_SOCKS_PORTS: Tuple[int, ...] = (
    10808,  # v2rayN 默认 SOCKS5 端口
    7897,
    7890,
    7891,
    1080,
    2081,
)

_ssl_ctx_verified: Optional[ssl.SSLContext] = None
_ssl_ctx_unverified: Optional[ssl.SSLContext] = None
_cached_good_route: Optional[Tuple[str, Optional[str], bool]] = None
_cached_route_setting_snapshot: Optional[str] = None


def build_compatible_ssl_context(verify: bool = True) -> ssl.SSLContext:
    """
    构建兼容 Windows 企业网关/本地代理及 OpenSSL 3.0 的 SSL 上下文：
    1. 开启 OP_IGNORE_UNEXPECTED_EOF，解决代理/网关关闭 TLS 时无 close_notify 引发的 ConnectError / EOF；
    2. 同时信任 certifi 证书库与 Windows 系统 ROOT/CA 证书库，解决本地安全软件/代理根证书未写入 certifi 的报错。
    """
    global _ssl_ctx_verified, _ssl_ctx_unverified
    eof_flag = getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)

    if not verify:
        if _ssl_ctx_unverified is None:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            if eof_flag:
                ctx.options |= eof_flag
            _ssl_ctx_unverified = ctx
        return _ssl_ctx_unverified

    if _ssl_ctx_verified is None:
        ctx = ssl.create_default_context(cafile=certifi.where())
        if eof_flag:
            ctx.options |= eof_flag
        if sys.platform == "win32" and hasattr(ssl, "enum_certificates"):
            for store_name in ("ROOT", "CA"):
                try:
                    for cert_bytes, encoding_type, _trust in ssl.enum_certificates(store_name):
                        if encoding_type == "x509_asn":
                            try:
                                ctx.load_verify_locations(cadata=cert_bytes)
                            except Exception:
                                pass
                except Exception:
                    pass
        _ssl_ctx_verified = ctx
    return _ssl_ctx_verified


def normalize_proxy_url(raw: str) -> Optional[str]:
    """
    规范化代理配置：
    - '' / 'auto' -> None（智能自动模式）
    - 'direct' / 'none' / 'off' / '直连' -> 'direct'（强制直连不走系统代理）
    - '127.0.0.1:7897' -> 'http://127.0.0.1:7897'
    - Windows 注册表多协议串 'http=127.0.0.1:7890;https=127.0.0.1:7890' -> 'http://127.0.0.1:7890'
    """
    s = (raw or "").strip()
    if not s or s.lower() == "auto":
        return None
    if s.lower() in {"direct", "none", "off", "false", "0", "直连"}:
        return "direct"

    # 处理 Windows 注册表形如 "http=127.0.0.1:7890;https=127.0.0.1:7890;socks=127.0.0.1:7891"
    if "=" in s and "://" not in s:
        parts_map: Dict[str, str] = {}
        for seg in s.replace(",", ";").split(";"):
            if "=" in seg:
                k, _, v = seg.partition("=")
                k_clean = k.strip().lower()
                v_clean = v.strip()
                if k_clean and v_clean:
                    parts_map[k_clean] = v_clean
        if "https" in parts_map:
            s = parts_map["https"]
            if "://" not in s:
                s = "http://" + s
        elif "http" in parts_map:
            s = parts_map["http"]
            if "://" not in s:
                s = "http://" + s
        elif "socks" in parts_map or "socks5" in parts_map:
            sv = parts_map.get("socks5") or parts_map.get("socks") or ""
            s = sv if "://" in sv else f"socks5://{sv}"

    if "://" not in s:
        s = "http://" + s

    low = s.lower()
    if low.startswith("socks5h://"):
        s = "socks5://" + s[len("socks5h://"):]
        low = s.lower()
    elif low.startswith("socks://"):
        s = "socks5://" + s[len("socks://"):]
        low = s.lower()

    if low.startswith("socks") and not HAS_SOCKSIO:
        return None

    return s


def detect_system_proxy() -> Optional[str]:
    """检测当前操作系统环境变量或 Windows 注册表配置的代理地址"""
    for env_key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(env_key, "").strip()
        if val:
            norm = normalize_proxy_url(val)
            if norm and norm != "direct":
                return norm

    try:
        sys_proxies = urllib.request.getproxies() or {}
        for k in ("https", "http", "all", "socks"):
            val = (sys_proxies.get(k) or "").strip()
            if val:
                if k == "socks" and "://" not in val:
                    val = "socks5://" + val
                norm = normalize_proxy_url(val)
                if norm and norm != "direct":
                    return norm
    except Exception:
        pass
    return None


def _is_local_port_listening(port: int, timeout: float = 0.06) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_active_local_proxies() -> List[str]:
    """毫秒级扫描本机 127.0.0.1 正在监听的常见代理端口"""
    all_ports = sorted(set(COMMON_LOCAL_HTTP_PORTS) | (set(COMMON_LOCAL_SOCKS_PORTS) if HAS_SOCKSIO else set()))
    open_ports = {p for p in all_ports if _is_local_port_listening(p)}
    if not open_ports:
        return []

    candidates: List[str] = []
    for p in COMMON_LOCAL_HTTP_PORTS:
        if p in open_ports:
            url = f"http://127.0.0.1:{p}"
            if url not in candidates:
                candidates.append(url)
    if HAS_SOCKSIO:
        for p in COMMON_LOCAL_SOCKS_PORTS:
            if p in open_ports:
                url = f"socks5://127.0.0.1:{p}"
                if url not in candidates:
                    candidates.append(url)
    return candidates


def reset_cached_route() -> None:
    global _cached_good_route
    _cached_good_route = None


def _build_route_candidates(proxy_setting: str) -> List[Tuple[str, Optional[str], bool]]:
    """
    生成有序的网络尝试路线列表：[(路线描述, proxy_url或None, verify_ssl), ...]
    全部采用 trust_env=False 显式接管代理控制权，避免被失效注册表或脏环境变量卡死。
    """
    global _cached_good_route, _cached_route_setting_snapshot
    clean_setting = (proxy_setting or "").strip()
    if _cached_route_setting_snapshot != clean_setting:
        _cached_good_route = None
        _cached_route_setting_snapshot = clean_setting

    norm = normalize_proxy_url(clean_setting)
    routes: List[Tuple[str, Optional[str], bool]] = []

    def _add(label: str, p_url: Optional[str], ver: bool = True) -> None:
        for existing in routes:
            if existing[1] == p_url and existing[2] == ver:
                return
        routes.append((label, p_url, ver))

    if norm == "direct":
        _add("强制直连", None, True)
        return routes

    if norm:
        _add(f"指定代理 ({norm})", norm, True)
        return routes

    # 智能自动模式 (auto)
    if _cached_good_route is not None:
        _add(_cached_good_route[0], _cached_good_route[1], _cached_good_route[2])

    sys_p = detect_system_proxy()
    local_active = probe_active_local_proxies()

    if sys_p:
        _add(f"系统代理 ({sys_p})", sys_p, True)
        for lp in local_active:
            _add(f"本机活跃代理 ({lp})", lp, True)
        _add("直连/TUN虚拟网卡", None, True)
    else:
        # 系统未开系统代理开关时：若探测到本机开着梯子端口，优先尝试活跃代理，同时兼顾 TUN 直连
        if local_active:
            for lp in local_active:
                _add(f"本机活跃代理 ({lp})", lp, True)
            _add("直连/TUN虚拟网卡", None, True)
        else:
            _add("本机直连", None, True)

    return routes


def format_net_exception(exc: Exception) -> str:
    msg = str(exc).strip()
    name = type(exc).__name__
    if not msg:
        return name
    msg_one_line = " ".join(msg.split())
    if len(msg_one_line) > 130:
        msg_one_line = msg_one_line[:130] + "..."
    return f"{name}: {msg_one_line}"


def _is_certificate_error(exc: Exception) -> bool:
    txt = f"{type(exc).__name__} {exc}".lower()
    return "certificate_verify_failed" in txt or "cert" in txt or "self signed" in txt or "unable to get local issuer" in txt


def _is_connection_level_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError, ssl.SSLError)):
        return True
    # ReadTimeout / WriteTimeout 说明 TCP+TLS 已连通，不盲目当成通道不通去轮询其他端口
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
        return False
    txt = f"{type(exc).__name__} {exc}".lower()
    return any(k in txt for k in ("connecterror", "proxyerror", "unexpected_eof", "ssl", "connection refused", "10061", "10054", "10060"))


async def smart_http_request(
    method: str,
    url: str,
    *,
    proxy_setting: str = "",
    timeout: float = 90.0,
    allow_ssl_fallback: bool = True,
    on_route_healed: Optional[Any] = None,
    **kwargs: Any,
) -> httpx.Response:
    """
    带自动代理探活、失效系统代理旁路与 OpenSSL 3 兼容的 HTTP 请求器。
    """
    global _cached_good_route
    routes = _build_route_candidates(proxy_setting)
    route_errors: List[str] = []

    follow_redir = bool(kwargs.pop("follow_redirects", True))
    for idx, (label, p_url, verify_flag) in enumerate(routes):
        # 首个候选给足 10s 连接超时，后续备选探活通道采用 4.5s 快速连接超时防卡顿
        conn_timeout = min(10.0, timeout) if idx == 0 else min(4.5, timeout)
        t_cfg = httpx.Timeout(timeout, connect=conn_timeout)

        attempts_for_route = [verify_flag]
        for v_mode in attempts_for_route:
            ssl_ctx = build_compatible_ssl_context(verify=v_mode)
            try:
                async with httpx.AsyncClient(
                    timeout=t_cfg,
                    proxy=p_url,
                    verify=ssl_ctx,
                    trust_env=False,
                    follow_redirects=follow_redir,
                ) as client:
                    resp = await client.request(method, url, **kwargs)

                prev_cached = _cached_good_route
                _cached_good_route = (label, p_url, v_mode)
                if idx > 0 and prev_cached != _cached_good_route and callable(on_route_healed):
                    try:
                        on_route_healed(label)
                    except Exception:
                        pass
                return resp
            except Exception as exc:
                # 若是本地网关/杀软注入自签证书导致的证书校验失败，同路线自动降级 verify=False 重试一次
                if v_mode and allow_ssl_fallback and _is_certificate_error(exc) and (False not in attempts_for_route):
                    attempts_for_route.append(False)
                    continue

                err_desc = f"{label} -> {format_net_exception(exc)}"
                route_errors.append(err_desc)
                if _cached_good_route and _cached_good_route[1] == p_url:
                    _cached_good_route = None

                # 若不是连接建立层面的错误（例如已经是 60s ReadTimeout），不再轮询其它端口直接抛出
                if not _is_connection_level_error(exc):
                    raise

    summary = " | ".join(route_errors[:3])
    raise httpx.ConnectError(f"无法连接目标服务器（{summary}）")


async def diagnose_gemini_connection(
    api_key: str,
    model_name: str = "gemini-4-hydrogen",
    proxy_setting: str = "",
) -> Dict[str, Any]:
    """
    一键诊断当前电脑访问 Google Gemini API 的网络通道与密钥有效性，返回直观中文建议。
    """
    sys_proxy = detect_system_proxy()
    local_proxies = probe_active_local_proxies()
    key = (api_key or "").strip()
    model = (model_name or "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"

    if not key:
        return {
            "ok": False,
            "system_proxy": sys_proxy or "未检测到系统代理",
            "local_proxies": local_proxies,
            "message": "请先填写 Gemini API Key 后再点击测试连通性",
        }

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
    payload = {
        "contents": [{"role": "user", "parts": [{"text": "Reply JSON: {\"ok\": true}"}]}],
        "generationConfig": {"temperature": 0.0, "responseMimeType": "application/json"},
    }

    reset_cached_route()
    t0 = time.monotonic()
    try:
        resp = await smart_http_request(
            "POST",
            url,
            proxy_setting=proxy_setting,
            timeout=18.0,
            json=payload,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        used_label = _cached_good_route[0] if _cached_good_route else "默认通道"
        used_proxy = _cached_good_route[1] if _cached_good_route else None

        if resp.status_code == 200:
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": latency_ms,
                "used_route": used_label,
                "recommended_proxy": used_proxy or ("direct" if (proxy_setting or "").strip().lower() == "direct" else ""),
                "system_proxy": sys_proxy or "未开启",
                "local_proxies": local_proxies,
                "message": f"✅ 连通成功！走【{used_label}】访问谷歌 {model} 正常（耗时 {latency_ms}ms）",
            }
        body_short = resp.text[:220]
        if resp.status_code in (400, 401, 403) and ("API_KEY" in body_short.upper() or "KEY" in body_short.upper() or resp.status_code in (401, 403)):
            return {
                "ok": False,
                "network_reachable": True,
                "status_code": resp.status_code,
                "latency_ms": latency_ms,
                "used_route": used_label,
                "system_proxy": sys_proxy or "未开启",
                "local_proxies": local_proxies,
                "message": f"⚠️ 网络已连上谷歌服务器（{used_label}，{latency_ms}ms），但 API Key 被拒绝 (HTTP {resp.status_code})，请核对密钥是否复制完整",
            }
        if resp.status_code == 404:
            return {
                "ok": False,
                "network_reachable": True,
                "status_code": 404,
                "latency_ms": latency_ms,
                "used_route": used_label,
                "system_proxy": sys_proxy or "未开启",
                "local_proxies": local_proxies,
                "message": f"⚠️ 网络已连上谷歌服务器（{used_label}），但模型名称「{model}」不存在 (404)，请改为 gemini-4-hydrogen 或 gemini-2.5-flash",
            }
        if resp.status_code == 429:
            return {
                "ok": True,
                "status_code": 429,
                "latency_ms": latency_ms,
                "used_route": used_label,
                "recommended_proxy": used_proxy or "",
                "system_proxy": sys_proxy or "未开启",
                "local_proxies": local_proxies,
                "message": f"✅ 网络通道完全正常（{used_label}，{latency_ms}ms）！当前返回 429 仅表示该 Key 当前分钟/今日免费额度繁忙，软件会自动排队或切换备用模型",
            }
        return {
            "ok": False,
            "network_reachable": True,
            "status_code": resp.status_code,
            "latency_ms": latency_ms,
            "used_route": used_label,
            "system_proxy": sys_proxy or "未开启",
            "local_proxies": local_proxies,
            "message": f"⚠️ 网络已连通谷歌（{used_label}），谷歌返回 HTTP {resp.status_code}: {body_short[:120]}",
        }
    except Exception as exc:
        hint = "请确认电脑上的科学上网/代理软件已启动且节点可访问 Google"
        if sys_proxy and not local_proxies:
            hint = f"检测到系统残留代理 {sys_proxy} 但本机对应端口未启动！请打开代理软件，或将代理设为 direct"
        elif not sys_proxy and not local_proxies:
            hint = "未检测到系统代理，且本机常见代理端口（7897/7890/10809/10808等）均未开启；请先启动科学上网工具，或在下方手动填写代理地址（如 http://127.0.0.1:端口号）"
        elif local_proxies:
            hint = f"已尝试本机端口 {', '.join(local_proxies)} 仍无法连通谷歌，请检查代理软件内的海外节点是否超时或把 googleapis.com 加入了代理规则"
        return {
            "ok": False,
            "network_reachable": False,
            "system_proxy": sys_proxy or "未开启",
            "local_proxies": local_proxies,
            "message": f"❌ 连接谷歌失败：{hint}。（底层详情：{format_net_exception(exc)}）",
        }
