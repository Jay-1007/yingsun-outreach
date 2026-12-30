import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, List, Optional, Tuple

from .config import (
    get_attachments_dir,
    get_data_dir,
    get_db_path,
    get_local_version_info,
    get_uploads_dir,
    is_cloud_mode,
)
from .crypto_store import SECRET_SETTING_KEYS, decrypt_secret_with_key, encrypt_secret, get_master_key_file
from .database import (
    add_log,
    extract_registrable_domain,
    get_conn,
    init_db,
    now_str,
)


def _extract_basename(raw_path: str) -> str:
    """兼容 Windows (D:\\foo\\bar.pdf) 与 POSIX (/opt/foo/bar.pdf) 提取纯文件名"""
    s = (raw_path or "").strip()
    if not s:
        return ""
    if "\\" in s:
        return PureWindowsPath(s).name
    return Path(s).name


def resolve_catalog_file(raw_path: str, strict: bool = False) -> Optional[Path]:
    """
    把数据库里记录的产品图册路径解析成可以安全发送的真实文件，找不到返回 None。
    只认当前工作空间 uploads 目录内的文件：路径可能来自用户上传的迁移包，绝不能照着它去读服务器上的任意文件！
    桌面单机版兼容旧安装目录里的历史图册（strict=True 时不放行，用于处理刚导入的数据）。
    """
    s = (raw_path or "").strip()
    if not s:
        return None
    uploads = get_uploads_dir().resolve()
    for cand in (Path(s), uploads / (_extract_basename(s) or "_")):
        try:
            real = cand.resolve()
            if real.is_file() and uploads in real.parents:
                return real
        except (OSError, ValueError):
            continue
    if not strict and not is_cloud_mode() and Path(s).is_file():
        return Path(s)
    return None


def _remap_catalog_and_attachment_paths(
    conn: sqlite3.Connection, uploads_dir: Path, attachments_dir: Path, untrusted_products: bool = False
) -> int:
    """
    将迁移后的 Windows/旧机绝对路径自动重写为当前工作空间的真实路径。
    untrusted_products=True 表示 products 表来自上传的迁移包：指向 uploads 之外的图册路径一律清空。
    """
    fixed = 0
    prods = conn.execute("SELECT id, catalog_pdf_path, catalog_pdf_name FROM products").fetchall()
    for p in prods:
        old_path = (p["catalog_pdf_path"] or "").strip()
        if not old_path:
            continue
        real = resolve_catalog_file(old_path, strict=untrusted_products)
        if real is None and not untrusted_products:
            continue
        new_path = str(real) if real else ""
        if new_path != old_path:
            conn.execute("UPDATE products SET catalog_pdf_path = ? WHERE id = ?", (new_path, p["id"]))
            fixed += 1

    msgs = conn.execute(
        "SELECT id, lead_id, attachments_json FROM messages WHERE attachments_json IS NOT NULL AND attachments_json != '' AND attachments_json != '[]'"
    ).fetchall()
    for m in msgs:
        try:
            att_list = json.loads(m["attachments_json"] or "[]")
        except Exception:
            continue
        if not isinstance(att_list, list) or not att_list:
            continue
        changed = False
        new_list = []
        for item in att_list:
            if not isinstance(item, dict):
                new_list.append(item)
                continue
            p_str = str(item.get("path") or "").strip()
            if p_str and not Path(p_str).exists():
                bname = _extract_basename(p_str)
                cand1 = attachments_dir / str(m["lead_id"]) / bname
                cand2 = uploads_dir / bname
                if bname and cand1.exists():
                    item = {**item, "path": str(cand1)}
                    changed = True
                elif bname and cand2.exists():
                    item = {**item, "path": str(cand2)}
                    changed = True
            new_list.append(item)
        if changed:
            conn.execute(
                "UPDATE messages SET attachments_json = ? WHERE id = ?",
                (json.dumps(new_list, ensure_ascii=False), m["id"]),
            )
            fixed += 1
    return fixed


def create_export_bundle_zip() -> Tuple[Path, str, Dict[str, Any]]:
    """
    将当前工作空间的全部核心数据（SQLite 一致性热备 + .master.key + 产品图册 uploads + 历史附件 attachments）
    安全打包为单个 .zip 迁移包，返回 (临时zip路径, 建议下载文件名, 统计摘要)。
    """
    data_dir = get_data_dir()
    db_path = get_db_path()
    uploads_dir = get_uploads_dir()
    attachments_dir = get_attachments_dir()
    master_key_file = get_master_key_file()

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    download_name = f"zhituo_ai_data_{ts}.zip"
    tmp_dir = Path(tempfile.mkdtemp(prefix="zhituo_export_"))
    snap_db = tmp_dir / "outreach.db"
    zip_path = tmp_dir / download_name

    # 使用 SQLite 原生 online backup API 生成 100% 事务一致的干净快照（不锁死运行中的 WAL 库）
    with get_conn() as src_conn:
        dst_conn = sqlite3.connect(str(snap_db))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()

        leads_cnt = src_conn.execute("SELECT COUNT(*) AS c FROM leads").fetchone()["c"]
        ab_cnt = src_conn.execute("SELECT COUNT(*) AS c FROM leads WHERE grade IN ('A','B')").fetchone()["c"]
        sent_cnt = src_conn.execute("SELECT COUNT(*) AS c FROM messages WHERE direction = 'outbound'").fetchone()["c"]
        replied_cnt = src_conn.execute("SELECT COUNT(*) AS c FROM leads WHERE status = 'replied'").fetchone()["c"]
        acc_cnt = src_conn.execute("SELECT COUNT(*) AS c FROM mail_accounts").fetchone()["c"]

    ver = get_local_version_info().get("version", "1.7.2")
    manifest = {
        "format": "zhituo_ai_bundle_v1",
        "exported_at": now_str(),
        "version": ver,
        "stats": {
            "leads_total": leads_cnt,
            "grade_ab": ab_cnt,
            "sent_total": sent_cnt,
            "replied_total": replied_cnt,
            "accounts_total": acc_cnt,
        },
    }

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.write(snap_db, "outreach.db")
        if master_key_file.exists():
            zf.write(master_key_file, ".master.key")
        if uploads_dir.exists():
            for fp in sorted(uploads_dir.rglob("*")):
                if fp.is_file():
                    rel = fp.relative_to(data_dir).as_posix()
                    zf.write(fp, rel)
        if attachments_dir.exists():
            for fp in sorted(attachments_dir.rglob("*")):
                if fp.is_file():
                    rel = fp.relative_to(data_dir).as_posix()
                    zf.write(fp, rel)

    try:
        snap_db.unlink(missing_ok=True)
    except Exception:
        pass
    return zip_path, download_name, manifest["stats"]


def _safe_extract_bundle(zip_bytes: bytes, dest_dir: Path) -> None:
    tmp_zip = dest_dir / "upload.zip"
    tmp_zip.write_bytes(zip_bytes)
    with zipfile.ZipFile(tmp_zip, "r") as zf:
        for member in zf.infolist():
            name = member.filename.replace("\\", "/")
            if not name or name.startswith("/") or ".." in Path(name).parts:
                continue
            target = (dest_dir / name).resolve()
            if not str(target).startswith(str(dest_dir.resolve())):
                continue
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
    tmp_zip.unlink(missing_ok=True)


def _find_extracted_root(extract_dir: Path) -> Path:
    """兼容用户直接压缩整个 userdata 文件夹（带一层子目录）或使用一键导出的 zip"""
    if (extract_dir / "outreach.db").is_file():
        return extract_dir
    for cand in extract_dir.rglob("outreach.db"):
        if cand.is_file():
            return cand.parent
    raise ValueError("压缩包内未找到有效的 outreach.db 数据库文件，请使用软件【一键导出全部数据】生成的 zip 包")


def _clean_cloud_proxy_if_needed(conn: sqlite3.Connection) -> bool:
    """云端环境下自动将 Windows 遗留的 127.0.0.1 本地梯子代理切换为云端直连 direct"""
    if not is_cloud_mode():
        return False
    row = conn.execute("SELECT value FROM settings WHERE key = 'gemini_proxy'").fetchone()
    val = (row["value"] if row else "") or ""
    low = val.strip().lower()
    if any(k in low for k in ("127.0.0.1", "localhost", "0.0.0.0")):
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('gemini_proxy', 'direct') ON CONFLICT(key) DO UPDATE SET value = 'direct'"
        )
        return True
    return False


def import_bundle_replace(zip_bytes: bytes) -> Dict[str, Any]:
    """
    完整覆盖恢复：将迁移包原封不动恢复到当前工作空间，同时自动备份旧数据、修复跨系统路径与本地代理，
    并安全暂停自动运行防双开撞客。
    """
    data_dir = get_data_dir()
    db_path = get_db_path()
    uploads_dir = get_uploads_dir()
    attachments_dir = get_attachments_dir()
    master_key_file = get_master_key_file()

    tmp_dir = Path(tempfile.mkdtemp(prefix="zhituo_import_replace_"))
    try:
        _safe_extract_bundle(zip_bytes, tmp_dir)
        src_root = _find_extracted_root(tmp_dir)
        src_db = src_root / "outreach.db"

        # 校验 SQLite 完整性
        chk = sqlite3.connect(str(src_db))
        try:
            tables = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "leads" not in tables or "settings" not in tables:
                raise ValueError("数据包缺少核心数据表 (leads/settings)，无法恢复")
        finally:
            chk.close()

        # 备份当前旧数据到 backups/pre_import_xxx 防误操作
        backup_dir = data_dir / "backups" / f"pre_import_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("outreach.db", ".master.key"):
            fp = data_dir / fname
            if fp.is_file():
                shutil.copy2(fp, backup_dir / fname)

        # 删除旧 WAL/SHM 残余避免与新 DB 冲突
        for suffix in ("-wal", "-shm"):
            Path(str(db_path) + suffix).unlink(missing_ok=True)

        shutil.copy2(src_db, db_path)
        src_key = src_root / ".master.key"
        if src_key.is_file():
            shutil.copy2(src_key, master_key_file)
            try:
                os.chmod(master_key_file, 0o600)
            except Exception:
                pass

        # 合并复制图册与附件文件
        for sub_name, target_sub in (("uploads", uploads_dir), ("attachments", attachments_dir)):
            src_sub = src_root / sub_name
            if src_sub.is_dir():
                shutil.copytree(src_sub, target_sub, dirs_exist_ok=True)

        # 补齐最新表结构 & 自动修复 Windows 路径和本地代理
        init_db()
        with get_conn() as conn:
            fixed_paths = _remap_catalog_and_attachment_paths(
                conn, uploads_dir, attachments_dir, untrusted_products=True
            )
            proxy_cleaned = _clean_cloud_proxy_if_needed(conn)
            # 防双开撞客：导入完成后自动先设为暂停，提醒用户关闭旧电脑自动运行后再开启云端开关
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('autopilot_enabled', '0') ON CONFLICT(key) DO UPDATE SET value = '0'"
            )
            leads_cnt = conn.execute("SELECT COUNT(*) AS c FROM leads").fetchone()["c"]
            ab_cnt = conn.execute("SELECT COUNT(*) AS c FROM leads WHERE grade IN ('A','B')").fetchone()["c"]
            sent_cnt = conn.execute("SELECT COUNT(*) AS c FROM messages WHERE direction = 'outbound'").fetchone()["c"]
            replied_cnt = conn.execute("SELECT COUNT(*) AS c FROM leads WHERE status = 'replied'").fetchone()["c"]
            acc_cnt = conn.execute("SELECT COUNT(*) AS c FROM mail_accounts").fetchone()["c"]

        add_log(
            "数据迁移",
            f"已完整恢复迁移数据包：{leads_cnt} 条线索（精准 {ab_cnt} 家）、{sent_cnt} 条发件、{replied_cnt} 家回信、{acc_cnt} 个发信邮箱"
            + ("，并已自动切换英国云端直连" if proxy_cleaned else ""),
            "success",
        )
        return {
            "mode": "replace",
            "leads_total": leads_cnt,
            "grade_ab": ab_cnt,
            "sent_total": sent_cnt,
            "replied_total": replied_cnt,
            "accounts_total": acc_cnt,
            "fixed_paths": fixed_paths,
            "proxy_switched_direct": proxy_cleaned,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _status_rank(status: str) -> int:
    order = {
        "discovered": 1,
        "customs_need_web": 1,
        "scraped": 2,
        "filtered": 2,
        "standby_b": 3,
        "queued": 4,
        "sent_1": 5,
        "sent_2": 6,
        "bounced": 7,
        "replied": 8,
        "blacklisted": 9,
    }
    return order.get((status or "").strip(), 0)


def import_bundle_merge(zip_bytes: bytes) -> Dict[str, Any]:
    """
    智能去重合并导入：把另一台电脑（如同事电脑）跑出来的客户、发件、回信、邮箱账号安全合并到当前工作空间，
    按邮箱 / 主域名去重，老数据一条不丢，自动跨密钥重加密邮箱密码与 API Key！
    """
    uploads_dir = get_uploads_dir()
    attachments_dir = get_attachments_dir()
    tmp_dir = Path(tempfile.mkdtemp(prefix="zhituo_import_merge_"))

    try:
        _safe_extract_bundle(zip_bytes, tmp_dir)
        src_root = _find_extracted_root(tmp_dir)
        src_db = src_root / "outreach.db"
        src_key_file = src_root / ".master.key"
        src_master_key = src_key_file.read_bytes().strip()[:32] if src_key_file.is_file() else b""

        # 先把源图册与附件文件拷贝到当前工作空间（不覆盖同名旧文件）
        for sub_name, target_sub in (("uploads", uploads_dir), ("attachments", attachments_dir)):
            src_sub = src_root / sub_name
            if src_sub.is_dir():
                for fp in src_sub.rglob("*"):
                    if fp.is_file():
                        rel = fp.relative_to(src_sub)
                        dst = target_sub / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        if not dst.exists():
                            shutil.copy2(fp, dst)

        src_conn = sqlite3.connect(str(src_db))
        src_conn.row_factory = sqlite3.Row
        init_db()

        added_accounts = 0
        added_leads = 0
        skipped_dup_leads = 0
        upgraded_leads = 0
        added_messages = 0

        try:
            with get_conn() as dst_conn:
                # 1) 目标活跃产品 ID（如目标产品未上传图册而源产品有图册则补上）
                active_prod = dst_conn.execute(
                    "SELECT * FROM products ORDER BY is_active DESC, id ASC LIMIT 1"
                ).fetchone()
                target_pid = int(active_prod["id"]) if active_prod else 1

                # 2) 补齐目标库缺失的加密 API Key（不覆盖目标已有 Key）
                src_settings = {
                    r["key"]: r["value"] for r in src_conn.execute("SELECT key, value FROM settings").fetchall()
                }
                for sk in SECRET_SETTING_KEYS:
                    dst_row = dst_conn.execute("SELECT value FROM settings WHERE key = ?", (sk,)).fetchone()
                    dst_val = (dst_row["value"] if dst_row else "") or ""
                    if not dst_val and src_settings.get(sk):
                        plain = decrypt_secret_with_key(src_settings[sk], src_master_key)
                        if plain:
                            dst_conn.execute(
                                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                                (sk, encrypt_secret(plain)),
                            )

                # 3) 合并发信邮箱账号（按 lower(email) 去重，自动跨密钥重加密密码！）
                src_acc_id_map: Dict[int, int] = {}
                dst_acc_by_email: Dict[str, int] = {
                    (r["email"] or "").strip().lower(): int(r["id"])
                    for r in dst_conn.execute("SELECT id, email FROM mail_accounts").fetchall()
                }
                for sa in src_conn.execute("SELECT * FROM mail_accounts ORDER BY id ASC").fetchall():
                    em = (sa["email"] or "").strip().lower()
                    if not em:
                        continue
                    if em in dst_acc_by_email:
                        src_acc_id_map[int(sa["id"])] = dst_acc_by_email[em]
                        continue
                    plain_pw = decrypt_secret_with_key(sa["app_password"], src_master_key)
                    enc_pw = encrypt_secret(plain_pw) if plain_pw else sa["app_password"]
                    cur = dst_conn.execute(
                        """
                        INSERT INTO mail_accounts (
                            email, app_password, display_name, sender_person_name, sender_title, product_id,
                            smtp_host, smtp_port, imap_host, imap_port, daily_limit, min_interval_min, max_interval_min,
                            sent_today, sent_date, last_sent_at, last_imap_check_at, enabled, status_note, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sa["email"], enc_pw, sa["display_name"], sa["sender_person_name"], sa["sender_title"],
                            target_pid, sa["smtp_host"], sa["smtp_port"], sa["imap_host"], sa["imap_port"],
                            sa["daily_limit"], sa["min_interval_min"], sa["max_interval_min"],
                            0, "", sa["last_sent_at"], sa["last_imap_check_at"], sa["enabled"], sa["status_note"],
                            sa["created_at"] or now_str(),
                        ),
                    )
                    new_aid = int(cur.lastrowid)
                    dst_acc_by_email[em] = new_aid
                    src_acc_id_map[int(sa["id"])] = new_aid
                    added_accounts += 1

                # 4) 构建目标库现有客户去重索引（邮箱 & 主域名）
                dst_by_email: Dict[str, Dict[str, Any]] = {}
                dst_by_regdom: Dict[str, Dict[str, Any]] = {}
                for dl in dst_conn.execute("SELECT id, email, domain, status, grade FROM leads").fetchall():
                    info = dict(dl)
                    em = (info["email"] or "").strip().lower()
                    if em:
                        dst_by_email[em] = info
                    rd = extract_registrable_domain(info["domain"] or "")
                    if rd:
                        dst_by_regdom[rd] = info

                # 读取目标表真实列集合，避免旧版源库缺列报错
                dst_lead_cols = [r["name"] for r in dst_conn.execute("PRAGMA table_info(leads)").fetchall() if r["name"] != "id"]
                src_lead_cols = {r["name"] for r in src_conn.execute("PRAGMA table_info(leads)").fetchall()}
                copy_lead_cols = [c for c in dst_lead_cols if c in src_lead_cols]

                src_lead_id_map: Dict[int, int] = {}
                for sl in src_conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall():
                    sl_dict = dict(sl)
                    em = (sl_dict.get("email") or "").strip().lower()
                    rd = extract_registrable_domain(sl_dict.get("domain") or "")
                    matched = dst_by_email.get(em) if em else None
                    if not matched and rd:
                        matched = dst_by_regdom.get(rd)

                    if matched:
                        skipped_dup_leads += 1
                        dst_lid = int(matched["id"])
                        src_lead_id_map[int(sl_dict["id"])] = dst_lid
                        # 若源库里该客户进展更深（例如同事电脑已发信或客户已回信/退订拉黑），同步推进状态防重复骚扰！
                        if _status_rank(sl_dict.get("status") or "") > _status_rank(matched.get("status") or ""):
                            dst_conn.execute(
                                """
                                UPDATE leads SET
                                    status = ?,
                                    last_sent_at = CASE WHEN ? != '' THEN ? ELSE last_sent_at END,
                                    replied_at = CASE WHEN ? != '' THEN ? ELSE replied_at END,
                                    reply_intent = CASE WHEN ? != '' THEN ? ELSE reply_intent END,
                                    unread_reply = CASE WHEN ? = 'replied' THEN 1 ELSE unread_reply END,
                                    next_action_at = CASE WHEN ? IN ('replied','blacklisted','bounced') THEN '' ELSE next_action_at END
                                WHERE id = ?
                                """,
                                (
                                    sl_dict.get("status"),
                                    sl_dict.get("last_sent_at") or "", sl_dict.get("last_sent_at") or "",
                                    sl_dict.get("replied_at") or "", sl_dict.get("replied_at") or "",
                                    sl_dict.get("reply_intent") or "", sl_dict.get("reply_intent") or "",
                                    sl_dict.get("status") or "",
                                    sl_dict.get("status") or "",
                                    dst_lid,
                                ),
                            )
                            matched["status"] = sl_dict.get("status")
                            upgraded_leads += 1
                        continue

                    # 插入新客户
                    vals: List[Any] = []
                    for c in copy_lead_cols:
                        if c == "product_id":
                            vals.append(target_pid)
                        elif c == "assigned_account_id":
                            vals.append(src_acc_id_map.get(int(sl_dict.get("assigned_account_id") or 0), 0))
                        elif c == "batch_id":
                            vals.append(0)
                        else:
                            vals.append(sl_dict.get(c))
                    placeholders = ",".join("?" for _ in copy_lead_cols)
                    cur = dst_conn.execute(
                        f"INSERT INTO leads ({','.join(copy_lead_cols)}) VALUES ({placeholders})",
                        vals,
                    )
                    new_lid = int(cur.lastrowid)
                    src_lead_id_map[int(sl_dict["id"])] = new_lid
                    new_info = {
                        "id": new_lid,
                        "email": sl_dict.get("email") or "",
                        "domain": sl_dict.get("domain") or "",
                        "status": sl_dict.get("status") or "",
                        "grade": sl_dict.get("grade") or "",
                    }
                    if em:
                        dst_by_email[em] = new_info
                    if rd:
                        dst_by_regdom[rd] = new_info
                    added_leads += 1

                # 5) 合并往来消息 messages（去重）
                dst_msg_cols = [r["name"] for r in dst_conn.execute("PRAGMA table_info(messages)").fetchall() if r["name"] != "id"]
                src_msg_cols = {r["name"] for r in src_conn.execute("PRAGMA table_info(messages)").fetchall()}
                copy_msg_cols = [c for c in dst_msg_cols if c in src_msg_cols]

                existing_msg_sigs = set()
                for dm in dst_conn.execute(
                    "SELECT lead_id, direction, message_id_header, created_at, subject FROM messages"
                ).fetchall():
                    if dm["message_id_header"]:
                        existing_msg_sigs.add((int(dm["lead_id"]), dm["direction"], "mid:" + dm["message_id_header"]))
                    existing_msg_sigs.add((int(dm["lead_id"]), dm["direction"], f"ts:{dm['created_at']}|{(dm['subject'] or '')[:60]}"))

                for sm in src_conn.execute("SELECT * FROM messages ORDER BY id ASC").fetchall():
                    sm_dict = dict(sm)
                    src_lid = int(sm_dict.get("lead_id") or 0)
                    dst_lid = src_lead_id_map.get(src_lid)
                    if not dst_lid:
                        continue
                    mid_hdr = (sm_dict.get("message_id_header") or "").strip()
                    sig_mid = (dst_lid, sm_dict.get("direction"), "mid:" + mid_hdr) if mid_hdr else None
                    sig_ts = (dst_lid, sm_dict.get("direction"), f"ts:{sm_dict.get('created_at')}|{(sm_dict.get('subject') or '')[:60]}")
                    if (sig_mid and sig_mid in existing_msg_sigs) or sig_ts in existing_msg_sigs:
                        continue

                    # 若有源附件目录 attachments/<src_lid> 且 lead_id 变了，拷贝到 attachments/<dst_lid>
                    if src_lid != dst_lid:
                        old_att_dir = attachments_dir / str(src_lid)
                        new_att_dir = attachments_dir / str(dst_lid)
                        if old_att_dir.is_dir():
                            shutil.copytree(old_att_dir, new_att_dir, dirs_exist_ok=True)

                    vals = []
                    for c in copy_msg_cols:
                        if c == "lead_id":
                            vals.append(dst_lid)
                        elif c == "account_id":
                            vals.append(src_acc_id_map.get(int(sm_dict.get("account_id") or 0), 0))
                        else:
                            vals.append(sm_dict.get(c))
                    placeholders = ",".join("?" for _ in copy_msg_cols)
                    dst_conn.execute(
                        f"INSERT INTO messages ({','.join(copy_msg_cols)}) VALUES ({placeholders})",
                        vals,
                    )
                    if sig_mid:
                        existing_msg_sigs.add(sig_mid)
                    existing_msg_sigs.add(sig_ts)
                    added_messages += 1

                _remap_catalog_and_attachment_paths(dst_conn, uploads_dir, attachments_dir)
                leads_total = dst_conn.execute("SELECT COUNT(*) AS c FROM leads").fetchone()["c"]
                ab_total = dst_conn.execute("SELECT COUNT(*) AS c FROM leads WHERE grade IN ('A','B')").fetchone()["c"]

        finally:
            src_conn.close()

        add_log(
            "智能合并",
            f"合并导入完成：新增客户 {added_leads} 家、去重跳过 {skipped_dup_leads} 家（同步进展 {upgraded_leads} 家）、新增往来邮件 {added_messages} 条、新增邮箱 {added_accounts} 个",
            "success",
        )
        return {
            "mode": "merge",
            "added_leads": added_leads,
            "skipped_dup_leads": skipped_dup_leads,
            "upgraded_leads": upgraded_leads,
            "added_messages": added_messages,
            "added_accounts": added_accounts,
            "leads_total": leads_total,
            "grade_ab": ab_total,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
