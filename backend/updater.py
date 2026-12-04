import base64
import hashlib
import io
import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.parse import urlparse

import httpx

from .config import APP_ROOT, get_local_version_info
from .database import add_log, get_setting

DEFAULT_MANIFEST_URL = "https://raw.githubusercontent.com/Jay-1007/yingsun-outreach/main/version.json"
FALLBACK_API_URL = "https://api.github.com/repos/Jay-1007/yingsun-outreach/contents/version.json"
DEFAULT_ZIP_URL = "https://github.com/Jay-1007/yingsun-outreach/archive/refs/heads/main.zip"
TRUSTED_UPDATE_HOSTS = {"github.com", "codeload.github.com", "raw.githubusercontent.com", "api.github.com"}


def _version_tuple(v: str) -> Tuple[int, ...]:
    nums = []
    for part in (v or "0.0.0").strip().lstrip("vV").split("."):
        try:
            nums.append(int(part))
        except ValueError:
            nums.append(0)
    return tuple(nums)


def _is_trusted_https_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").lower()
        return any(host == th or host.endswith("." + th) for th in TRUSTED_UPDATE_HOSTS)
    except Exception:
        return False


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


async def _fetch_remote_manifest(manifest_url: str) -> Dict[str, Any]:
    if not _is_trusted_https_url(manifest_url):
        raise ValueError("更新源必须为受信任的 GitHub HTTPS 地址")

    headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=headers) as client:
        # 优先通过无缓存的 GitHub Contents API 获取最新 version.json（避免 raw CDN 5分钟缓存延迟）
        if "Jay-1007/yingsun-outreach" in manifest_url:
            try:
                api_resp = await client.get(FALLBACK_API_URL)
                if api_resp.status_code == 200:
                    meta = api_resp.json()
                    raw_b64 = (meta.get("content") or "").replace("\n", "")
                    return json.loads(base64.b64decode(raw_b64).decode("utf-8"))
            except Exception:
                pass

        resp = await client.get(manifest_url)
        resp.raise_for_status()
        return resp.json()


async def check_for_updates(simulate_demo: bool = False) -> Dict[str, Any]:
    local_info = get_local_version_info()
    current_ver = local_info.get("version", "1.2.0")

    if simulate_demo:
        return {
            "has_update": True,
            "current_version": current_ver,
            "latest_version": "1.3.0",
            "is_demo": True,
            "changelog": [
                "演示预览：Mac 端发布新版本后，Windows 端右下角会自动弹出此卡片",
                "已启用 HTTPS 官方域名锁定与全文件 SHA-256 哈希防篡改强校验",
            ],
            "download_zip_url": "",
        }

    manifest_url = get_setting("update_manifest_url", "").strip() or DEFAULT_MANIFEST_URL

    try:
        remote = await _fetch_remote_manifest(manifest_url)
        latest_ver = str(remote.get("version") or current_ver).strip()
        has_new = _version_tuple(latest_ver) > _version_tuple(current_ver)
        return {
            "has_update": has_new,
            "current_version": current_ver,
            "latest_version": latest_ver,
            "changelog": remote.get("changelog") or ["性能优化与安全加固"],
            "download_zip_url": remote.get("download_zip_url") or DEFAULT_ZIP_URL,
            "has_sha256_manifest": bool(remote.get("files_sha256")),
            "is_demo": False,
        }
    except Exception as exc:
        return {
            "has_update": False,
            "current_version": current_ver,
            "latest_version": current_ver,
            "error": f"检查更新暂未连通仓库: {exc}",
        }


async def apply_online_update(download_zip_url: str) -> Tuple[bool, str]:
    """
    安全在线升级流程：
    1. 校验下载源属于可信 HTTPS GitHub 官方域名；
    2. 拉取远程 version.json 中的 files_sha256 哈希指纹表；
    3. 在隔离临时目录解压并对每个代码文件逐一校验 SHA-256 指纹 100% 一致后才覆盖应用目录。
    """
    zip_url = (download_zip_url or DEFAULT_ZIP_URL).strip()
    if not _is_trusted_https_url(zip_url):
        return False, "安全拦截：拒绝从非官方可信 HTTPS 域名下载更新包"

    manifest_url = get_setting("update_manifest_url", "").strip() or DEFAULT_MANIFEST_URL
    try:
        remote_manifest = await _fetch_remote_manifest(manifest_url)
        expected_hashes: Dict[str, str] = remote_manifest.get("files_sha256") or {}
        if not expected_hashes:
            return False, "安全拦截：远程版本清单缺少 files_sha256 完整性哈希签名，已拒绝覆盖"

        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            resp = await client.get(zip_url)
            resp.raise_for_status()
            zip_bytes = resp.content

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                zf.extractall(tmp_path)

            candidate_root = tmp_path
            if not (candidate_root / "version.json").exists():
                for sub in tmp_path.iterdir():
                    if sub.is_dir() and (sub / "version.json").exists():
                        candidate_root = sub
                        break

            if not (candidate_root / "backend").exists():
                return False, "更新包结构校验未通过（缺少核心目录）"

            # 逐文件严格验证 SHA-256 哈希指纹，差 1 个字节立即中止回滚！
            for rel_file, exp_sha in expected_hashes.items():
                norm_rel = Path(rel_file)
                if norm_rel.is_absolute() or ".." in norm_rel.parts:
                    return False, f"安全拦截：非法文件路径 {rel_file}"
                target_f = candidate_root / norm_rel
                if not target_f.exists() or not target_f.is_file():
                    return False, f"完整性校验失败：更新包缺失文件 {rel_file}"
                actual_sha = _sha256_file(target_f)
                if actual_sha.lower() != str(exp_sha).lower():
                    return False, f"SHA-256 哈希校验不匹配 ({rel_file})，已拒绝安装！"

            for folder in ("backend", "frontend"):
                src_dir = candidate_root / folder
                dst_dir = APP_ROOT / folder
                if src_dir.exists():
                    shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)

            if (candidate_root / "version.json").exists():
                shutil.copy2(candidate_root / "version.json", APP_ROOT / "version.json")

        new_ver = get_local_version_info().get("version", "")
        add_log("软件更新", f"SHA-256 完整性校验通过，已安全升级至 v{new_ver}", "success")
        return True, f"SHA-256 校验通过，已升级至 v{new_ver}！正在自动热重载..."
    except Exception as exc:
        return False, f"更新安装失败: {exc}"
