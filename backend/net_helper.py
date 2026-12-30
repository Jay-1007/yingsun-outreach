import asyncio
import importlib.util
import ipaddress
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
_cached_good_routes: Dict[str, Tuple[str, Optional[str], bool]] = {}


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


# ==================== 云端内网防护（SSRF） ====================
# 官网抓取、机器人 Webhook、发信/收信服务器地址都由租户自己填写。云端若照单全收，
# 就能借服务器之手访问只监听本机的服务（trade-os 等）。桌面版跑在用户自己电脑上，且梯子会返回
# 198.18.x.x 假 IP，因此以下检查只在云端模式生效。

UNSAFE_TARGET_MSG = "安全拦截：不允许访问内网或本机地址"


class UnsafeTargetError(httpx.ConnectError):
    """目标地址解析到内网 / 本机 / 保留网段"""


def is_public_ip(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address((ip_text or "").split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        # 拆出 IPv6 里内嵌的 IPv4，防止用 ::ffff:127.0.0.1 之类写法绕过
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in ipaddress.ip_network("64:ff9b::/96"):
            embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return is_public_ip(str(embedded))
    return ip.is_global and not ip.is_multicast


def ensure_public_host(host: str, port: int) -> None:
    """同步版检查（供 SMTP / IMAP 后台线程使用）：云端模式下主机名解析到非公网地址就拒绝连接"""
    if not _is_cloud_env():
        return
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return  # 域名解析失败交给后续真实连接去报错
    if any(not is_public_ip(info[4][0]) for info in infos):
        raise UnsafeTargetError(f"{UNSAFE_TARGET_MSG}（{host}）")


class PublicOnlyTransport(httpx.AsyncBaseTransport):
    """
    只允许连接公网地址的 httpx 传输层。先解析域名并检查，再直接连接检查过的那个 IP，
    每一次重定向也会重新走这里，因此跳转到内网、检查后再改 DNS 的手法都无效。
    """

    def __init__(self, verify: Any = True) -> None:
        self._verify = verify
        self._inner: Dict[str, httpx.AsyncHTTPTransport] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise httpx.ConnectError(f"域名解析失败: {host}", request=request) from exc
        # IPv4 优先：不少云主机没有 IPv6 出口
        ips = list(dict.fromkeys(i[4][0] for i in sorted(infos, key=lambda x: x[0] != socket.AF_INET)))
        public_ips = [ip for ip in ips if is_public_ip(ip)]
        if not public_ips:
            raise UnsafeTargetError(f"{UNSAFE_TARGET_MSG}（{host}）", request=request)

        # 按主机名分开连接池，避免同一 CDN IP 上的不同站点复用到错误证书的连接
        inner = self._inner.get(host)
        if inner is None:
            inner = self._inner[host] = httpx.AsyncHTTPTransport(verify=self._verify)
        extensions = dict(request.extensions)
        extensions["sni_hostname"] = host
        last_exc: Optional[Exception] = None
        for ip in public_ips[:3]:
            try:
                return await inner.handle_async_request(
                    httpx.Request(
                        request.method,
                        request.url.copy_with(host=ip),
                        headers=request.headers,
                        stream=request.stream,
                        extensions=extensions,
                    )
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def aclose(self) -> None:
        for inner in self._inner.values():
            await inner.aclose()


def public_only_transport(verify: Any = True) -> Optional[httpx.AsyncBaseTransport]:
    """访问租户填写的网址时传给 httpx.AsyncClient(transport=...)；桌面版返回 None，沿用默认行为"""
    return PublicOnlyTransport(verify) if _is_cloud_env() else None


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
    """毫秒级扫描本机 127.0.0.1 正在监听的常见代理端口（云端直连模式直接跳过）"""
    if os.environ.get("ZHITUO_CLOUD_MODE", "").strip().lower() in ("1", "true", "yes", "on"):
        return []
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
    _cached_good_routes.clear()


def _is_cloud_env() -> bool:
    return os.environ.get("ZHITUO_CLOUD_MODE", "").strip().lower() in ("1", "true", "yes", "on")


def _build_route_candidates(proxy_setting: str) -> List[Tuple[str, Optional[str], bool]]:
    """
    生成有序的网络尝试路线列表：[(路线描述, proxy_url或None, verify_ssl), ...]
    全部采用 trust_env=False 显式接管代理控制权，避免被失效注册表或脏环境变量卡死。
    按 proxy_setting 分槽缓存最优路线，多租户不同代理配置并发请求互不干扰。
    """
    clean_setting = (proxy_setting or "").strip()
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

    # 云端模式留空/auto 时直接走云端直连，绝不扫描宿主机端口或受宿主环境变量干扰
    if _is_cloud_env():
        _add("云端直连", None, True)
        return routes

    # 智能自动模式 (auto)
    cached_route = _cached_good_routes.get(clean_setting)
    if cached_route is not None:
        _add(cached_route[0], cached_route[1], cached_route[2])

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
    cache_key = (proxy_setting or "").strip()
    routes = _build_route_candidates(proxy_setting)
    route_errors: List[str] = []

    follow_redir = bool(kwargs.pop("follow_redirects", True))
    for idx, (label, p_url, verify_flag) in enumerate(routes):
        if p_url and _is_cloud_env():
            # 云端租户若填了本机或内网代理（常见于从电脑版照抄 127.0.0.1:7897），改走云端直连，不去碰服务器自己的端口
            try:
                p_parsed = httpx.URL(p_url)
                await asyncio.to_thread(ensure_public_host, p_parsed.host, p_parsed.port or 80)
            except (UnsafeTargetError, httpx.InvalidURL):
                label, p_url = "云端直连", None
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

                prev_cached = _cached_good_routes.get(cache_key)
                new_cached = (label, p_url, v_mode)
                _cached_good_routes[cache_key] = new_cached
                if idx > 0 and prev_cached != new_cached and callable(on_route_healed):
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
                cur_cached = _cached_good_routes.get(cache_key)
                if cur_cached and cur_cached[1] == p_url:
                    _cached_good_routes.pop(cache_key, None)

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
        cached_used = _cached_good_routes.get((proxy_setting or "").strip())
        used_label = cached_used[0] if cached_used else "默认通道"
        used_proxy = cached_used[1] if cached_used else None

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
