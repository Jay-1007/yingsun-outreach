import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import get_cloud_root, is_cloud_mode, sanitize_workspace_id

COOKIE_NAME = "zhituo_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 天免重复登录

_auth_lock = threading.RLock()
_login_attempts: Dict[str, List[float]] = {}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _auth_db_path() -> Path:
    return get_cloud_root() / "auth.db"


def _get_session_secret() -> bytes:
    sec_file = get_cloud_root() / ".session.secret"
    if sec_file.exists():
        raw = sec_file.read_bytes().strip()
        if len(raw) >= 32:
            return raw[:32]
    key = secrets.token_bytes(32)
    sec_file.parent.mkdir(parents=True, exist_ok=True)
    sec_file.write_bytes(key)
    try:
        os.chmod(sec_file, 0o600)
    except Exception:
        pass
    return key


@contextmanager
def _get_auth_conn():
    with _auth_lock:
        dbp = _auth_db_path()
        dbp.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(dbp), timeout=20.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    iters = 260000
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters, dklen=32)
    return f"pbkdf2_sha256${iters}${base64.urlsafe_b64encode(salt).decode('ascii')}${base64.urlsafe_b64encode(dk).decode('ascii')}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = (stored_hash or "").split("$")
        if len(parts) == 4 and parts[0] == "pbkdf2_sha256":
            iters = int(parts[1])
            salt = base64.urlsafe_b64decode(parts[2].encode("ascii"))
            expected = base64.urlsafe_b64decode(parts[3].encode("ascii"))
            got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters, dklen=len(expected))
            return hmac.compare_digest(got, expected)
        if len(parts) == 6 and parts[0] == "scrypt" and hasattr(hashlib, "scrypt"):
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = base64.urlsafe_b64decode(parts[4].encode("ascii"))
            expected = base64.urlsafe_b64decode(parts[5].encode("ascii"))
            got = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
            return hmac.compare_digest(got, expected)
        return False
    except Exception:
        return False


def validate_username(username: str) -> str:
    u = (username or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{3,32}", u):
        raise ValueError("账号名仅支持 3~32 位字母、数字、下划线、点或短横线")
    return u


def _ensure_auth_column(conn: sqlite3.Connection, table: str, col: str, definition: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")


def init_auth_db() -> None:
    if not is_cloud_mode():
        return
    with _get_auth_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                display_name TEXT DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user',
                workspace_id TEXT NOT NULL,
                workspace_label TEXT DEFAULT '',
                company_group TEXT DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                token_version INTEGER NOT NULL DEFAULT 1,
                last_login_at TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )
        _ensure_auth_column(conn, "users", "company_group", "TEXT DEFAULT ''")
        # 若通过环境变量指定了初始超级管理员账号，自动建号（幂等不覆盖已有密码）
        init_user = os.environ.get("ZHITUO_INIT_ADMIN_USER", "").strip()
        init_pass = os.environ.get("ZHITUO_INIT_ADMIN_PASS", "").strip()
        init_label = os.environ.get("ZHITUO_INIT_ADMIN_LABEL", "总部主空间").strip() or "总部主空间"
        init_group = os.environ.get("ZHITUO_INIT_COMPANY_GROUP", "盈顺").strip()
        if init_user and init_pass:
            u_clean = validate_username(init_user)
            exists = conn.execute("SELECT id, company_group FROM users WHERE lower(username) = lower(?)", (u_clean,)).fetchone()
            if not exists:
                ws_id = sanitize_workspace_id(u_clean)
                conn.execute(
                    """
                    INSERT INTO users (username, password_hash, display_name, role, workspace_id, workspace_label, company_group, enabled, token_version, created_at)
                    VALUES (?, ?, ?, 'admin', ?, ?, ?, 1, 1, ?)
                    """,
                    (u_clean, hash_password(init_pass), "超级管理员", ws_id, init_label, init_group, _now_str()),
                )
            elif init_group and not (exists["company_group"] or "").strip():
                conn.execute("UPDATE users SET company_group = ? WHERE id = ?", (init_group, exists["id"]))


def check_rate_limit(client_ip: str) -> Optional[str]:
    now = time.time()
    key = client_ip or "unknown"
    with _auth_lock:
        recent = [ts for ts in _login_attempts.get(key, []) if now - ts < 300.0]
        _login_attempts[key] = recent
        if len(recent) >= 10:
            return "登录失败次数过多，为防暴力破解已锁定 5 分钟，请稍后再试"
    return None


def record_login_failure(client_ip: str) -> None:
    key = client_ip or "unknown"
    with _auth_lock:
        _login_attempts.setdefault(key, []).append(time.time())


def clear_login_failures(client_ip: str) -> None:
    key = client_ip or "unknown"
    with _auth_lock:
        _login_attempts.pop(key, None)


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    u = (username or "").strip()
    if not u or not password:
        return None
    with _get_auth_conn() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE lower(username) = lower(?) LIMIT 1", (u,)
        ).fetchone()
        if not row:
            return None
        if int(row["enabled"] or 0) != 1:
            raise ValueError("该账号已被管理员停用，请联系管理员开启")
        if not verify_password(password, row["password_hash"]):
            return None
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_now_str(), row["id"]))
        return _public_user_dict(dict(row))


def _public_user_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row.get("display_name") or row["username"],
        "role": row.get("role") or "user",
        "workspace_id": row["workspace_id"],
        "workspace_label": row.get("workspace_label") or row["workspace_id"],
        "company_group": (row.get("company_group") or "").strip(),
        "enabled": int(row.get("enabled", 1)),
        "token_version": int(row.get("token_version", 1)),
        "last_login_at": row.get("last_login_at") or "",
        "created_at": row.get("created_at") or "",
    }


def create_session_token(user: Dict[str, Any]) -> str:
    payload = {
        "u": user["username"],
        "v": int(user.get("token_version", 1)),
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_get_session_secret(), b64.encode("ascii"), hashlib.sha256).digest()
    b64_sig = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{b64}.{b64_sig}"


def verify_session_token(token: str) -> Optional[Dict[str, Any]]:
    if not token or "." not in token:
        return None
    try:
        b64, b64_sig = token.split(".", 1)
        expected_sig = hmac.new(_get_session_secret(), b64.encode("ascii"), hashlib.sha256).digest()
        expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
        if not hmac.compare_digest(b64_sig, expected_b64):
            return None
        pad = "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode((b64 + pad).encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        username = str(payload.get("u") or "").strip()
        tok_ver = int(payload.get("v", 1))
        if not username:
            return None
        with _get_auth_conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ? LIMIT 1", (username,)).fetchone()
            if not row:
                return None
            if int(row["enabled"] or 0) != 1:
                return None
            if int(row["token_version"] or 1) != tok_ver:
                return None
            return _public_user_dict(dict(row))
    except Exception:
        return None


def list_users() -> List[Dict[str, Any]]:
    with _get_auth_conn() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
        return [_public_user_dict(dict(r)) for r in rows]


def list_active_workspace_ids() -> List[str]:
    if not is_cloud_mode():
        return []
    with _get_auth_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT workspace_id FROM users WHERE enabled = 1 ORDER BY workspace_id ASC"
        ).fetchall()
        return [str(r["workspace_id"]) for r in rows if r["workspace_id"]]


def list_peer_workspace_ids_in_same_group(current_ws_id: Optional[str]) -> List[str]:
    """返回与当前工作空间属于同一非空公司防撞组 (company_group) 的其他独立工作空间 ID，用于后台隐形防撞单（零泄密）"""
    if not is_cloud_mode() or not current_ws_id:
        return []
    try:
        with _get_auth_conn() as conn:
            grp_rows = conn.execute(
                "SELECT DISTINCT trim(company_group) AS g FROM users WHERE workspace_id = ? AND trim(COALESCE(company_group, '')) != ''",
                (current_ws_id,),
            ).fetchall()
            groups = [r["g"] for r in grp_rows if r["g"]]
            if not groups:
                return []
            placeholders = ",".join("?" for _ in groups)
            peer_rows = conn.execute(
                f"""
                SELECT DISTINCT workspace_id FROM users
                WHERE workspace_id != ?
                  AND trim(COALESCE(company_group, '')) IN ({placeholders})
                ORDER BY workspace_id ASC
                """,
                [current_ws_id, *groups],
            ).fetchall()
            return [str(r["workspace_id"]) for r in peer_rows if r["workspace_id"]]
    except Exception:
        return []


def create_user(
    username: str,
    password: str,
    display_name: str = "",
    role: str = "user",
    workspace_mode: str = "isolated",
    shared_workspace_id: str = "",
    workspace_label: str = "",
    company_group: str = "",
) -> Dict[str, Any]:
    u = validate_username(username)
    if len((password or "").strip()) < 6:
        raise ValueError("密码长度至少需要 6 位")
    clean_role = "admin" if role == "admin" else "user"
    clean_group = (company_group or "").strip()[:40]

    if workspace_mode == "shared":
        ws_id = sanitize_workspace_id(shared_workspace_id)
        if not ws_id:
            raise ValueError("共享协同模式必须指定目标工作空间")
        ws_lbl = (workspace_label or "").strip() or f"共享空间 ({ws_id})"
    else:
        ws_id = sanitize_workspace_id(f"ws_{u}")
        ws_lbl = (workspace_label or "").strip() or f"{display_name or u} 独立空间"

    with _get_auth_conn() as conn:
        dup = conn.execute("SELECT id FROM users WHERE lower(username) = lower(?)", (u,)).fetchone()
        if dup:
            raise ValueError(f"账号 {u} 已存在，请更换其他账号名")
        if workspace_mode == "shared":
            ex = conn.execute(
                "SELECT workspace_label, company_group FROM users WHERE workspace_id = ? LIMIT 1",
                (ws_id,),
            ).fetchone()
            if ex:
                if not (workspace_label or "").strip() and ex["workspace_label"]:
                    ws_lbl = ex["workspace_label"]
                if not clean_group and ex["company_group"]:
                    clean_group = ex["company_group"]
        conn.execute(
            """
            INSERT INTO users (username, password_hash, display_name, role, workspace_id, workspace_label, company_group, enabled, token_version, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1, ?)
            """,
            (u, hash_password(password), (display_name or u).strip(), clean_role, ws_id, ws_lbl, clean_group, _now_str()),
        )
        row = conn.execute("SELECT * FROM users WHERE username = ?", (u,)).fetchone()
        return _public_user_dict(dict(row))


def admin_update_user_group(username: str, company_group: str) -> None:
    clean_group = (company_group or "").strip()[:40]
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT id, workspace_id FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        conn.execute("UPDATE users SET company_group = ? WHERE workspace_id = ?", (clean_group, row["workspace_id"]))


def change_own_password(username: str, old_password: str, new_password: str) -> None:
    if len((new_password or "").strip()) < 6:
        raise ValueError("新密码至少需要 6 位字符")
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        if not verify_password(old_password, row["password_hash"]):
            raise ValueError("原密码不正确")
        conn.execute(
            "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ?",
            (hash_password(new_password), row["id"]),
        )


def admin_reset_password(username: str, new_password: str) -> None:
    if len((new_password or "").strip()) < 6:
        raise ValueError("新密码至少需要 6 位字符")
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        conn.execute(
            "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ?",
            (hash_password(new_password), row["id"]),
        )


def admin_toggle_user(username: str, operator_username: str) -> int:
    if username == operator_username:
        raise ValueError("不能禁用当前登录的管理员账号")
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT id, enabled FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        new_val = 0 if int(row["enabled"]) == 1 else 1
        conn.execute(
            "UPDATE users SET enabled = ?, token_version = token_version + 1 WHERE id = ?",
            (new_val, row["id"]),
        )
        return new_val


def admin_delete_user(username: str, operator_username: str) -> None:
    if username == operator_username:
        raise ValueError("不能删除当前登录的管理员账号")
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT id, role FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        if row["role"] == "admin":
            cnt = conn.execute("SELECT COUNT(*) AS c FROM users WHERE role = 'admin'").fetchone()["c"]
            if cnt <= 1:
                raise ValueError("必须至少保留 1 个超级管理员账号")
        conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
