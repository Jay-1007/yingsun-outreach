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
from typing import Any, Dict, List, Optional

from .config import get_cloud_root, is_cloud_mode, sanitize_workspace_id

COOKIE_NAME = "zhituo_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 天免重复登录

# 三级商用角色：
# - super_admin   : 平台总控（可开通外部新工厂总账号、可开本公司子账号、可全局监管与整厂启停）
# - company_admin : 工厂总账号（每家独立工厂 1 个，可在自己公司名下开通业务员子账号并查看本公司监管视图）
# - user          : 公司业务员子账号（独立客户库与邮箱池，自动归属本公司名下并享隐形防撞单，无管理权限）
ADMIN_ROLES = {"super_admin", "company_admin"}

_auth_lock = threading.RLock()
_login_attempts: Dict[str, List[float]] = {}


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _auth_db_path() -> Path:
    return get_cloud_root() / "auth.db"


def _get_session_secret() -> bytes:
    sec_file = get_cloud_root() / ".session.secret"
    if sec_file.exists():
        raw = sec_file.read_bytes()
        if len(raw) == 32:
            return raw  # 随机密钥首尾可能恰好是空白字节，不能 strip，否则会被误判过短而重新生成，导致全员掉登录
        raw = raw.strip()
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
    if not re.fullmatch(r"[a-zA-Z0-9_.@+-]{3,64}", u):
        raise ValueError("账号名支持 3~64 位字母、数字、邮箱(@)、点、下划线或短横线")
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
                max_sub_accounts INTEGER NOT NULL DEFAULT 5,
                enabled INTEGER NOT NULL DEFAULT 1,
                token_version INTEGER NOT NULL DEFAULT 1,
                last_login_at TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )
        _ensure_auth_column(conn, "users", "company_group", "TEXT DEFAULT ''")
        _ensure_auth_column(conn, "users", "max_sub_accounts", "INTEGER NOT NULL DEFAULT 5")
        # 平滑将旧版 role='admin' 升级为 super_admin
        conn.execute("UPDATE users SET role = 'super_admin' WHERE role = 'admin'")

        init_user = os.environ.get("ZHITUO_INIT_ADMIN_USER", "").strip()
        init_pass = os.environ.get("ZHITUO_INIT_ADMIN_PASS", "").strip()
        init_label = os.environ.get("ZHITUO_INIT_ADMIN_LABEL", "盈顺总部空间").strip() or "盈顺总部空间"
        init_group = os.environ.get("ZHITUO_INIT_COMPANY_GROUP", "盈顺").strip() or "盈顺"
        if init_user and init_pass:
            u_clean = validate_username(init_user)
            exists = conn.execute("SELECT id, company_group, role FROM users WHERE lower(username) = lower(?)", (u_clean,)).fetchone()
            if not exists:
                ws_id = sanitize_workspace_id(u_clean)
                conn.execute(
                    """
                    INSERT INTO users (username, password_hash, display_name, role, workspace_id, workspace_label, company_group, max_sub_accounts, enabled, token_version, created_at)
                    VALUES (?, ?, ?, 'super_admin', ?, ?, ?, 0, 1, 1, ?)
                    """,
                    (u_clean, hash_password(init_pass), "平台总控 / 总部账号", ws_id, init_label, init_group, _now_str()),
                )
            else:
                if exists["role"] != "super_admin":
                    conn.execute("UPDATE users SET role = 'super_admin', max_sub_accounts = 0 WHERE id = ?", (exists["id"],))
                if init_group and not (exists["company_group"] or "").strip():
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


def _public_user_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    role = row.get("role") or "user"
    if role == "admin":
        role = "super_admin"
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row.get("display_name") or row["username"],
        "role": role,
        "workspace_id": row["workspace_id"],
        "workspace_label": row.get("workspace_label") or row["workspace_id"],
        "company_group": (row.get("company_group") or "").strip(),
        "max_sub_accounts": int(row.get("max_sub_accounts") or 0),
        "enabled": int(row.get("enabled", 1)),
        "token_version": int(row.get("token_version", 1)),
        "last_login_at": row.get("last_login_at") or "",
        "created_at": row.get("created_at") or "",
    }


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


def list_users(company_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    with _get_auth_conn() as conn:
        if company_filter is not None:
            rows = conn.execute(
                "SELECT * FROM users WHERE trim(COALESCE(company_group, '')) = ? ORDER BY id ASC",
                (company_filter.strip(),),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
        return [_public_user_dict(dict(r)) for r in rows]


def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ? LIMIT 1", (username,)).fetchone()
        return _public_user_dict(dict(row)) if row else None


def list_active_workspace_ids() -> List[str]:
    if not is_cloud_mode():
        return []
    with _get_auth_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT workspace_id FROM users WHERE enabled = 1 ORDER BY workspace_id ASC"
        ).fetchall()
        return [str(r["workspace_id"]) for r in rows if r["workspace_id"]]


def list_peer_workspace_ids_in_same_group(current_ws_id: Optional[str]) -> List[str]:
    """返回与当前工作空间属于同一非空公司 (company_group) 的其他独立工作空间 ID，用于后台隐形防撞单（零泄密）"""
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


def _workspace_dir(ws_id: str) -> Path:
    return get_cloud_root() / "workspaces" / ws_id


def _workspace_owner_key(username: str, company: str) -> Dict[str, str]:
    return {"username": (username or "").strip().lower(), "company": (company or "").strip()}


def _can_use_workspace_dir(ws_id: str, username: str, company: str) -> bool:
    """磁盘上没有旧数据，或旧数据正是同公司同名账号删除后留下的，才允许使用该空间"""
    base = _workspace_dir(ws_id)
    if not (base / "outreach.db").exists():
        return True
    try:
        owner = json.loads((base / ".owner.json").read_text(encoding="utf-8"))
        return owner == _workspace_owner_key(username, company)
    except Exception:
        return False


def _allocate_workspace_id(conn: sqlite3.Connection, username: str, company: str) -> str:
    """
    为新账号分配独占工作空间。账号名允许 @ . + -，但空间名只保留字母数字与 _ -，
    因此 tian@abc 与 tian.abc 会得到同一个空间名；必须查重，否则不同工厂会共用同一个客户库！
    """
    base = sanitize_workspace_id(f"ws_{username}")
    taken = {
        str(r["workspace_id"] or "").lower()
        for r in conn.execute("SELECT DISTINCT workspace_id FROM users").fetchall()
    }
    if base.lower() not in taken and _can_use_workspace_dir(base, username, company):
        return base
    while True:
        cand = sanitize_workspace_id(f"{base[:50]}_{secrets.token_hex(4)}")
        if cand.lower() not in taken and not _workspace_dir(cand).exists():
            return cand


def create_company_account(
    username: str,
    password: str,
    company_name: str,
    display_name: str = "",
    max_sub_accounts: int = 5,
) -> Dict[str, Any]:
    """平台总控专属：为外部新工厂/新企业开通独立【工厂总账号】，完全物理隔离且可自行在其公司名下开子账号"""
    u = validate_username(username)
    if len((password or "").strip()) < 6:
        raise ValueError("密码长度至少需要 6 位")
    comp = (company_name or "").strip()[:40]
    if not comp:
        raise ValueError("请填写新工厂 / 公司名称（例如：永康五金厂）")
    quota = max(0, min(500, int(max_sub_accounts)))
    ws_lbl = f"{comp} 总部空间"
    disp = (display_name or "").strip() or f"{comp} 总账号"

    with _get_auth_conn() as conn:
        dup = conn.execute("SELECT id FROM users WHERE lower(username) = lower(?)", (u,)).fetchone()
        if dup:
            raise ValueError(f"账号 {u} 已存在，请更换其他账号名")
        dup_comp = conn.execute(
            "SELECT username FROM users WHERE lower(trim(company_group)) = lower(?) AND role IN ('super_admin', 'company_admin') LIMIT 1",
            (comp,),
        ).fetchone()
        if dup_comp:
            raise ValueError(f"公司【{comp}】已存在总账号 ({dup_comp['username']})，如需为该公司添人请直接开通其下属子账号")
        ws_id = _allocate_workspace_id(conn, u, comp)
        conn.execute(
            """
            INSERT INTO users (username, password_hash, display_name, role, workspace_id, workspace_label, company_group, max_sub_accounts, enabled, token_version, created_at)
            VALUES (?, ?, ?, 'company_admin', ?, ?, ?, ?, 1, 1, ?)
            """,
            (u, hash_password(password), disp, ws_id, ws_lbl, comp, quota, _now_str()),
        )
        row = conn.execute("SELECT * FROM users WHERE username = ?", (u,)).fetchone()
        return _public_user_dict(dict(row))


def create_sub_account(
    operator: Dict[str, Any],
    username: str,
    password: str,
    display_name: str = "",
    workspace_mode: str = "isolated",
    shared_workspace_id: str = "",
    workspace_label: str = "",
    target_company: str = "",
) -> Dict[str, Any]:
    """
    在指定公司名下开通【业务员子账号】：
    - 工厂总账号 (company_admin) 只能在自己公司名下开号，并受 max_sub_accounts 席位配额限制；
    - 平台总控 (super_admin) 默认开在自己公司名下，也可选择挂到任意已有公司名下；
    - 子账号自动继承该公司名 (company_group)，默认拥有独立客户库与邮箱池 + 自动开启同公司隐形防撞单！
    """
    u = validate_username(username)
    if len((password or "").strip()) < 6:
        raise ValueError("密码长度至少需要 6 位")

    op_role = operator.get("role")
    op_company = (operator.get("company_group") or "").strip()
    if op_role == "super_admin":
        comp = (target_company or "").strip() or op_company
    elif op_role == "company_admin":
        comp = op_company
    else:
        raise ValueError("当前账号无权开通子账号")

    if not comp:
        raise ValueError("缺少所属公司名称，无法开通子账号")

    with _get_auth_conn() as conn:
        dup = conn.execute("SELECT id FROM users WHERE lower(username) = lower(?)", (u,)).fetchone()
        if dup:
            raise ValueError(f"账号 {u} 已存在，请更换其他账号名")

        # 校验工厂总账号的子账号席位配额
        if op_role == "company_admin":
            max_sub = int(operator.get("max_sub_accounts") or 0)
            if max_sub > 0:
                cur_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM users WHERE trim(COALESCE(company_group, '')) = ? AND role = 'user'",
                    (comp,),
                ).fetchone()["c"]
                if cur_cnt >= max_sub:
                    raise ValueError(f"本公司子账号席位已达上限（{cur_cnt}/{max_sub} 个），请联系平台管理员扩容")

        if workspace_mode == "shared":
            ws_id = sanitize_workspace_id(shared_workspace_id or operator.get("workspace_id") or "")
            if not ws_id:
                raise ValueError("共享协同模式必须指定目标工作空间")
            # 防止工厂总账号把子账号挂进其他公司的空间
            ex = conn.execute(
                "SELECT workspace_label, company_group FROM users WHERE workspace_id = ? LIMIT 1",
                (ws_id,),
            ).fetchone()
            if not ex:
                raise ValueError("目标共享空间不存在")
            if op_role != "super_admin" and (ex["company_group"] or "").strip() != comp:
                raise ValueError("无权将子账号加入其他公司的数据空间")
            ws_lbl = (workspace_label or "").strip() or ex["workspace_label"] or f"{comp} 共享空间"
        else:
            ws_id = _allocate_workspace_id(conn, u, comp)
            ws_lbl = (workspace_label or "").strip() or f"{(display_name or u).strip()} 独立空间"

        conn.execute(
            """
            INSERT INTO users (username, password_hash, display_name, role, workspace_id, workspace_label, company_group, max_sub_accounts, enabled, token_version, created_at)
            VALUES (?, ?, ?, 'user', ?, ?, ?, 0, 1, 1, ?)
            """,
            (u, hash_password(password), (display_name or u).strip(), ws_id, ws_lbl, comp, _now_str()),
        )
        row = conn.execute("SELECT * FROM users WHERE username = ?", (u,)).fetchone()
        return _public_user_dict(dict(row))


def _assert_can_manage_target(operator: Dict[str, Any], target_row: sqlite3.Row) -> None:
    op_role = operator.get("role")
    if op_role == "super_admin":
        return
    if op_role == "company_admin":
        op_comp = (operator.get("company_group") or "").strip()
        tgt_comp = (target_row["company_group"] or "").strip()
        if tgt_comp != op_comp or target_row["role"] != "user":
            raise ValueError("权限不足：仅可管理本公司名下的业务员子账号")
        return
    raise ValueError("权限不足")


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


def admin_reset_password(operator: Dict[str, Any], username: str, new_password: str) -> None:
    if len((new_password or "").strip()) < 6:
        raise ValueError("新密码至少需要 6 位字符")
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        _assert_can_manage_target(operator, row)
        conn.execute(
            "UPDATE users SET password_hash = ?, token_version = token_version + 1 WHERE id = ?",
            (hash_password(new_password), row["id"]),
        )


def admin_toggle_user(operator: Dict[str, Any], username: str) -> int:
    if username == operator.get("username"):
        raise ValueError("不能停用当前登录账号")
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        _assert_can_manage_target(operator, row)
        new_val = 0 if int(row["enabled"]) == 1 else 1
        conn.execute(
            "UPDATE users SET enabled = ?, token_version = token_version + 1 WHERE id = ?",
            (new_val, row["id"]),
        )
        return new_val


def admin_toggle_company(operator: Dict[str, Any], company_name: str, enabled: int) -> int:
    """平台总控专属：一键停用或恢复某个外部工厂的全部账号（总账号+所有下属子账号，到期/续费管理神器）"""
    if operator.get("role") != "super_admin":
        raise ValueError("仅平台总控有权整厂启停")
    comp = (company_name or "").strip()
    if not comp:
        raise ValueError("公司名称不能为空")
    if comp == (operator.get("company_group") or "").strip():
        raise ValueError("不能一键停用平台总控所在的本公司")
    val = 1 if int(enabled) == 1 else 0
    with _get_auth_conn() as conn:
        cur = conn.execute(
            "UPDATE users SET enabled = ?, token_version = token_version + 1 WHERE trim(COALESCE(company_group, '')) = ? AND role != 'super_admin'",
            (val, comp),
        )
        return int(cur.rowcount or 0)


def admin_update_company_quota(operator: Dict[str, Any], username: str, max_sub_accounts: int) -> int:
    if operator.get("role") != "super_admin":
        raise ValueError("仅平台总控有权调整子账号席位上限")
    quota = max(0, min(500, int(max_sub_accounts)))
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT id, role FROM users WHERE username = ?", (username,)).fetchone()
        if not row or row["role"] != "company_admin":
            raise ValueError("目标不是工厂总账号")
        conn.execute("UPDATE users SET max_sub_accounts = ? WHERE id = ?", (quota, row["id"]))
        return quota


def admin_delete_user(operator: Dict[str, Any], username: str) -> None:
    if username == operator.get("username"):
        raise ValueError("不能删除当前登录账号")
    with _get_auth_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if not row:
            raise ValueError("账号不存在")
        _assert_can_manage_target(operator, row)
        if row["role"] == "super_admin":
            cnt = conn.execute("SELECT COUNT(*) AS c FROM users WHERE role = 'super_admin'").fetchone()["c"]
            if cnt <= 1:
                raise ValueError("必须至少保留 1 个平台总控账号")
        # 客户数据仍保留在磁盘：记下原主人，日后只有同公司同名账号重建时才能接回这份数据
        ws_dir = _workspace_dir(row["workspace_id"])
        # 加入他人共享空间的子账号不是主人，删除时不能改写归属
        if ws_dir.is_dir() and row["workspace_id"] == sanitize_workspace_id(f"ws_{row['username']}"):
            try:
                (ws_dir / ".owner.json").write_text(
                    json.dumps(_workspace_owner_key(row["username"], row["company_group"]), ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError:
                pass
        conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
