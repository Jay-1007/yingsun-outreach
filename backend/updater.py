import base64
import io
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, Tuple

import httpx

from .config import APP_ROOT, get_local_version_info
from .database import add_log, get_setting

DEFAULT_MANIFEST_URL = "https://raw.githubusercontent.com/Jay-1007/yingsun-outreach/main/version.json"
FALLBACK_API_URL = "https://api.github.com/repos/Jay-1007/yingsun-outreach/contents/version.json"
DEFAULT_ZIP_URL = "https://github.com/Jay-1007/yingsun-outreach/archive/refs/heads/main.zip"


def _version_tuple(v: str) -> Tuple[int, ...]:
    nums = []
    for part in (v or "0.0.0").strip().lstrip("vV").split("."):
        try:
            nums.append(int(part))
        except ValueError:
            nums.append(0)
    return tuple(nums)


async def _fetch_remote_manifest(manifest_url: str) -> Dict[str, Any]:
    headers = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=headers) as client:
        try:
            resp = await client.get(manifest_url)
            resp.raise_for_status()
            return resp.json()
        except Exception:
            # 若默认 raw 域名网络抖动，自动回退走 GitHub 官方 API 读取 version.json
            if "Jay-1007/yingsun-outreach" in manifest_url:
                api_resp = await client.get(FALLBACK_API_URL)
                api_resp.raise_for_status()
                meta = api_resp.json()
                raw_b64 = (meta.get("content") or "").replace("\n", "")
                return json.loads(base64.b64decode(raw_b64).decode("utf-8"))
            raise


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
                "点击『立即更新』即可秒级升级功能，本地密钥与客户数据 100% 保留",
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
            "changelog": remote.get("changelog") or ["性能优化与功能改进"],
            "download_zip_url": remote.get("download_zip_url") or DEFAULT_ZIP_URL,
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
    zip_url = (download_zip_url or DEFAULT_ZIP_URL).strip()
    try:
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

            for folder in ("backend", "frontend"):
                src_dir = candidate_root / folder
                dst_dir = APP_ROOT / folder
                if src_dir.exists():
                    shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)

            if (candidate_root / "version.json").exists():
                shutil.copy2(candidate_root / "version.json", APP_ROOT / "version.json")

        new_ver = get_local_version_info().get("version", "")
        add_log("软件更新", f"成功在线升级至新版本 v{new_ver}，正在无缝热加载新功能", "success")
        return True, f"已成功更新至 v{new_ver}！正在自动重载生效..."
    except Exception as exc:
        return False, f"更新安装失败: {exc}"
