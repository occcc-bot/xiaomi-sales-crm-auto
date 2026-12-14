#!/usr/bin/env python3
"""
本机个人微信自动增量采集桥接器 (驱动 weflow-cli + SQLCipher + SILK 语音转 WAV + 朋友圈 -> CRM SQLite)

设计要点：
  - 自动定位并切换至 ~/.weflow-cli/venv 运行（确保 sqlcipher3 与 silk-python 可用）
  - 严格跳过群聊 (@chatroom)、公众号 (gh_*) 与系统号，且在导出前跳过已标记为 colleague / ignored 的联系人
  - 遵循新版 CRM 状态机：自动分配 customer_code、尊重人工 locked_fields、解码 WAV 落入受管 media/voices 目录
  - 所有 SQLite 连接使用 contextlib.closing 严格关闭，杜绝 Windows 文件句柄泄漏
"""
from __future__ import annotations

import argparse
from contextlib import closing
import datetime as dt
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import wave
from typing import Any

VENV_PYTHON = pathlib.Path.home() / ".weflow-cli" / "venv" / (
    "Scripts/python.exe" if os.name == "nt" else "bin/python"
)

THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import crm_db  # noqa: E402

SYSTEM_PREFIXES = ("gh_", "brandsession", "brandservice", "notifymessage", "opencustomerservice")
SYSTEM_EXACT = {
    "weixin",
    "filehelper",
    "fmessage",
    "medianote",
    "floatbottle",
    "newsapp",
    "qmessage",
    "tmessage",
    "qqmail",
    "mphelper",
    "weibo",
    "lbsapp",
    "shakeapp",
    "voipapp",
    "voiceinputapp",
    "linkedinplugin",
}


def find_weflow_cli_bin() -> str:
    candidates = ["weflow-cli.cmd", "weflow-cli"] if os.name == "nt" else ["weflow-cli"]
    for c in candidates:
        found = shutil.which(c)
        if found:
            return found
    fallback_bins = (
        [pathlib.Path(os.environ.get("APPDATA", "")) / "npm" / "weflow-cli.cmd"]
        if os.name == "nt"
        else [
            pathlib.Path.home() / ".npm-global" / "bin" / "weflow-cli",
            pathlib.Path("/opt/homebrew/bin/weflow-cli"),
            pathlib.Path("/usr/local/bin/weflow-cli"),
        ]
    )
    for fb in fallback_bins:
        if fb.is_file():
            return str(fb)
    raise RuntimeError("未找到 weflow-cli，请先执行: npm install -g weflow-cli")


def find_weflow_root() -> pathlib.Path | None:
    env_root = os.environ.get("WEFLOW_CLI_ROOT")
    if env_root and (pathlib.Path(env_root) / "scripts" / "nt_common.py").exists():
        return pathlib.Path(env_root).resolve()

    if os.name == "nt" and os.environ.get("APPDATA"):
        appdata_pkg = (pathlib.Path(os.environ["APPDATA"]) / "npm" / "node_modules" / "weflow-cli").resolve()
        if (appdata_pkg / "scripts" / "nt_common.py").exists():
            return appdata_pkg

    try:
        npm_bin = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        if npm_bin:
            out = subprocess.check_output([npm_bin, "root", "-g"], text=True, encoding="utf-8", timeout=10).strip()
            pkg = (pathlib.Path(out) / "weflow-cli").resolve()
            if (pkg / "scripts" / "nt_common.py").exists():
                return pkg
    except Exception:
        pass

    sibling = THIS_DIR.parents[3] / "weflow-cli"
    if (sibling / "scripts" / "nt_common.py").exists():
        return sibling.resolve()
    return None


def is_private_human_chat(wxid: str) -> bool:
    if not wxid:
        return False
    low = wxid.lower()
    if "@chatroom" in low or "@im.chatroom" in low or "@holder" in low:
        return False
    if low in SYSTEM_EXACT:
        return False
    if any(low.startswith(p) for p in SYSTEM_PREFIXES):
        return False
    return True


def run_weflow_json(args: list[str], timeout: int = 120) -> dict[str, Any] | list[Any]:
    cli = find_weflow_cli_bin()
    proc = subprocess.run(
        [cli, *args, "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    out = (proc.stdout or "").strip()
    for idx, ch in enumerate(out):
        if ch in ("{", "["):
            try:
                return json.loads(out[idx:])
            except json.JSONDecodeError:
                continue
    raise RuntimeError(f"weflow-cli {' '.join(args)} 返回异常 (code={proc.returncode}): {(proc.stderr or out)[:240]}")


def check_wechat_health() -> dict[str, Any]:
    try:
        sess_resp = run_weflow_json(["sessions", "-n", "1"], timeout=15)
        if isinstance(sess_resp, dict) and sess_resp.get("success") is not False:
            return {"healthy": True, "label": "微信连接正常", "detail": "SQLCipher 密钥有效"}
        return {
            "healthy": False,
            "label": "微信密钥需刷新",
            "detail": str(sess_resp.get("error") if isinstance(sess_resp, dict) else "未知错误"),
            "fix_cmd": "weflow-cli dbkey --scan --save",
        }
    except Exception as exc:
        return {
            "healthy": False,
            "label": "微信未就绪",
            "detail": str(exc)[:200],
            "fix_cmd": "weflow-cli dbkey --scan --save",
        }


def load_weflow_modules() -> tuple[Any, Any, Any, Any] | None:
    root = find_weflow_root()
    if not root:
        return None
    scripts_dir = str(root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import nt_common  # type: ignore
        import nt_decrypt  # type: ignore
        import _utils  # type: ignore
        import sns_export  # type: ignore
        return nt_common, nt_decrypt, _utils, sns_export
    except Exception:
        return None


def load_detailed_contacts(mods: tuple[Any, Any, Any, Any] | None) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    if mods:
        nt_common, nt_decrypt, _utils, _ = mods
        cfg = _utils.load_config() or {}
        contact_db = cfg.get("contactDbPath") or ""
        if not contact_db and cfg.get("ntDbPath"):
            p = pathlib.Path(cfg["ntDbPath"]).parent.parent / "contact" / "contact.db"
            if p.exists():
                contact_db = str(p)
        if contact_db and os.path.exists(contact_db):
            conn = None
            try:
                ck = _utils.decrypt_lock(cfg.get("contactKey", "") or cfg.get("ntKey", "") or "")
                cs = _utils.decrypt_lock(cfg.get("contactSalt", "") or cfg.get("ntSalt", "") or "")
                pw = _utils.decrypt_lock(cfg.get("favPassphrase", "") or cfg.get("decryptKey", "") or "")
                dk, ds = nt_common.derive_database_key(contact_db, ck, cs, pw)
                conn, cur = nt_decrypt.connect_nt_db(contact_db, dk, ds)
                cur.execute("SELECT username, remark, nick_name, alias FROM contact")
                for username, remark, nick, alias in cur.fetchall():
                    if username and is_private_human_chat(username):
                        result[str(username)] = {
                            "remark": str(remark or "").strip(),
                            "nickname": str(nick or "").strip(),
                            "alias": str(alias or "").strip(),
                        }
            except Exception:
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

    if not result:
        try:
            data = run_weflow_json(["contacts", "-n", "5000"])
            rows = data.get("contacts", []) if isinstance(data, dict) else []
            for r in rows:
                u = str(r.get("username") or "")
                if is_private_human_chat(u):
                    result[u] = {
                        "remark": str(r.get("remark") or "").strip(),
                        "nickname": str(r.get("nickname") or r.get("displayName") or "").strip(),
                        "alias": str(r.get("alias") or "").strip(),
                    }
        except Exception:
            pass
    return result


def decode_silk_bytes_to_wav(blob: bytes, wav_path: pathlib.Path, sample_rate: int = 16000) -> bool:
    if not blob:
        return False
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import pysilk  # type: ignore

        pcm_buf = io.BytesIO()
        pysilk.decode(io.BytesIO(blob), pcm_buf, sample_rate)
        pcm_bytes = pcm_buf.getvalue()
        if not pcm_bytes:
            return False
        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)
        return wav_path.is_file() and wav_path.stat().st_size > 44
    except Exception:
        return False


def load_voice_blobs_for_talker(
    mods: tuple[Any, Any, Any, Any] | None, talker: str, wanted_local_ids: set[int]
) -> dict[int, bytes]:
    voices: dict[int, bytes] = {}
    if not mods or not wanted_local_ids:
        return voices
    nt_common, nt_decrypt, _utils, _ = mods
    cfg = _utils.load_config() or {}
    nt_db = cfg.get("ntDbPath") or ""
    if not nt_db or not os.path.exists(nt_db):
        return voices

    msg_folder = pathlib.Path(nt_db).parent
    media_shards = sorted(msg_folder.glob("media_*.db"))
    alt_media = msg_folder.parent / "media"
    if alt_media.is_dir():
        media_shards.extend(sorted(alt_media.glob("media_*.db")))

    fk = _utils.decrypt_lock(cfg.get("ntKey", "") or cfg.get("decryptKey", "") or "")
    fs = _utils.decrypt_lock(cfg.get("ntSalt", "") or "")
    pw = _utils.decrypt_lock(cfg.get("favPassphrase", "") or cfg.get("decryptKey", "") or "")

    for shard in media_shards:
        conn = None
        try:
            dk, ds = nt_common.derive_database_key(str(shard), fk, fs, pw)
            conn, cur = nt_decrypt.connect_nt_db(str(shard), dk, ds)
            cur.execute("SELECT rowid, user_name FROM Name2Id")
            names = {r[0]: r[1] for r in cur.fetchall()}
            target_chat_ids = [cid for cid, uname in names.items() if uname == talker]
            if not target_chat_ids:
                continue
            cid_ph = ",".join("?" for _ in target_chat_ids)
            lid_ph = ",".join("?" for _ in wanted_local_ids)
            cur.execute(
                f"SELECT local_id, voice_data FROM VoiceInfo "
                f"WHERE chat_name_id IN ({cid_ph}) AND local_id IN ({lid_ph}) AND voice_data IS NOT NULL",
                [*target_chat_ids, *wanted_local_ids],
            )
            for lid, blob in cur.fetchall():
                if blob:
                    voices[int(lid)] = bytes(blob)
        except Exception:
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return voices


def classify_msg_type(raw_type: int) -> str:
    base = int(raw_type or 0) & 0xFFFFFFFF
    if base == 1:
        return "text"
    if base == 3:
        return "image"
    if base == 34:
        return "voice"
    if base == 49:
        sub = int(raw_type or 0) >> 32
        if sub == 57:
            return "text"
        if sub == 6:
            return "file"
        return "app"
    return "other"


def _display_interactor(
    username: str,
    fallback_nickname: str,
    contacts_map: dict[str, dict[str, str]] | None,
) -> str:
    """将朋友圈点赞/评论人映射为备注或昵称，避免直接暴露原始 wxid。"""
    uname = str(username or "").strip()
    cinfo = (contacts_map or {}).get(uname, {})
    label = (cinfo.get("remark") or cinfo.get("nickname") or str(fallback_nickname or "")).strip()
    if label and not label.lower().startswith("wxid_"):
        return label
    return "共同好友" if uname else ""


def _format_sns_interactions(
    likes: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    location: str,
    author_wxid: str,
    contacts_map: dict[str, dict[str, str]] | None,
) -> str:
    like_names: list[str] = []
    for lk in likes or []:
        name = _display_interactor(lk.get("from_username", ""), lk.get("from_nickname", ""), contacts_map)
        if name and name not in like_names:
            like_names.append(name)

    comment_items: list[dict[str, str]] = []
    for cm in comments or []:
        text = str(cm.get("text") or cm.get("content") or "").strip()
        author = _display_interactor(cm.get("from_username", ""), cm.get("from_nickname", ""), contacts_map)
        to_u = str(cm.get("to_username") or "").strip()
        reply_to = ""
        if to_u and to_u != author_wxid:
            reply_to = _display_interactor(to_u, cm.get("to_nickname", ""), contacts_map)
        ctime = int(cm.get("create_time") or 0)
        t_str = dt.datetime.fromtimestamp(ctime).strftime("%m-%d %H:%M") if ctime > 86400 else ""
        if text or author:
            comment_items.append({
                "author": author or "共同好友",
                "reply_to": reply_to,
                "text": text,
                "time": t_str,
            })

    loc = str(location or "").strip()
    if not like_names and not comment_items and not loc:
        return "[]"
    payload: dict[str, Any] = {}
    if loc:
        payload["location"] = loc
    if like_names:
        payload["likes"] = like_names
    if comment_items:
        payload["comments"] = comment_items
    return json.dumps(payload, ensure_ascii=False)


def _sync_moments(
    conn: Any,
    mods: tuple[Any, Any, Any, Any] | None,
    target_wxids: set[str],
    since_ts: int,
    contacts_map: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    if not mods or not target_wxids:
        return {"status": "skipped", "reason": "no_targets_or_modules", "inserted": 0}
    nt_common, nt_decrypt, _utils, sns_export = mods
    cfg = _utils.load_config() or {}

    sns_candidates: list[pathlib.Path] = []
    if cfg.get("snsDbPath"):
        sns_candidates.append(pathlib.Path(cfg["snsDbPath"]))
    if cfg.get("ntDbPath"):
        sns_candidates.append(pathlib.Path(cfg["ntDbPath"]).parent.parent / "sns" / "sns.db")

    sns_db = next((p for p in sns_candidates if p.exists()), None)
    if not sns_db:
        return {"status": "skipped", "reason": "sns.db 尚未缓存（点开一次微信朋友圈即可生成）", "inserted": 0}

    sns_conn = None
    inserted = 0
    interactions_enriched = 0
    ts_now = crm_db.now_iso()
    moments_since_ts = min(since_ts, int(dt.datetime.now().timestamp()) - 14 * 86400) if since_ts > 0 else 0
    try:
        with open(sns_db, "rb") as fh:
            sns_salt_hex = fh.read(16).hex()
        key_map = nt_common.scan_key_map()
        pw = _utils.decrypt_lock(cfg.get("favPassphrase", "") or cfg.get("decryptKey", "") or "")
        sns_explicit_key = _utils.decrypt_lock(cfg.get("snsKey", "") or "")
        if sns_salt_hex not in key_map and not sns_explicit_key and not pw:
            return {
                "status": "skipped",
                "reason": "sns.db 密钥未加载（点开微信朋友圈后在管理员终端运行 weflow-cli dbkey --scan --save）",
                "inserted": 0,
            }
        fk = sns_explicit_key or _utils.decrypt_lock(cfg.get("ntKey", "") or "")
        fs = _utils.decrypt_lock(cfg.get("snsSalt", "") or cfg.get("ntSalt", "") or "")
        dk, ds = nt_common.derive_database_key(str(sns_db), fk, fs, pw)
        sns_conn, cur = nt_decrypt.connect_nt_db(str(sns_db), dk, ds)

        normalized_posts: list[dict[str, Any]] = []
        if hasattr(nt_decrypt, "get_sns_timeline"):
            tl_res = nt_decrypt.get_sns_timeline(
                cur, limit=2000, offset=0, usernames=None, start_time=moments_since_ts or None, with_comments=True
            )
            if isinstance(tl_res, dict) and tl_res.get("success"):
                for item in tl_res.get("timeline", []):
                    ptime = int(item.get("create_time") or 0)
                    if moments_since_ts and ptime and ptime < moments_since_ts:
                        continue
                    normalized_posts.append({
                        "author": str(item.get("username") or "").strip(),
                        "nickname": str(item.get("nickname") or "").strip(),
                        "time": ptime,
                        "timeText": dt.datetime.fromtimestamp(ptime).strftime("%Y-%m-%d %H:%M") if ptime > 0 else "",
                        "text": str(item.get("content") or "").strip(),
                        "media": item.get("media") or [],
                        "location": str(item.get("location") or "").strip(),
                        "likes": item.get("likes") or [],
                        "comments": item.get("comments") or [],
                    })
        if not normalized_posts:
            for p in sns_export.load_posts(cur, limit=0, user="", since=moments_since_ts, until=0, keep_raw=False):
                normalized_posts.append({
                    "author": str(p.get("author") or "").strip(),
                    "nickname": str(p.get("nickname") or "").strip(),
                    "time": int(p.get("time") or 0),
                    "timeText": str(p.get("timeText") or ""),
                    "text": str(p.get("text") or "").strip(),
                    "media": p.get("media") or [],
                    "location": "",
                    "likes": [],
                    "comments": [],
                })

        with conn:
            for p in normalized_posts:
                author = p["author"]
                if author not in target_wxids:
                    continue
                ptime = int(p["time"] or 0)
                text = p["text"]
                media = p["media"]
                comments_json = _format_sns_interactions(
                    p["likes"], p["comments"], p["location"], author, contacts_map
                )
                if comments_json != "[]":
                    interactions_enriched += 1
                uid_src = f"{author}:{ptime}:{text[:80]}"
                sns_uid = hashlib.sha1(uid_src.encode("utf-8")).hexdigest()[:20]
                cur_ins = conn.execute(
                    """
                    INSERT INTO moments (
                        wxid, sns_uid, author_nickname, create_time, time_text,
                        content, comments_json, media_json, archived, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(wxid, sns_uid) DO UPDATE SET
                        comments_json = excluded.comments_json,
                        archived = CASE WHEN moments.comments_json != excluded.comments_json THEN 0 ELSE moments.archived END
                    WHERE moments.comments_json != excluded.comments_json
                    """,
                    (
                        author,
                        sns_uid,
                        p["nickname"],
                        ptime,
                        p["timeText"] or (dt.datetime.fromtimestamp(ptime).strftime("%Y-%m-%d %H:%M") if ptime > 0 else ""),
                        text,
                        comments_json,
                        json.dumps(media, ensure_ascii=False),
                        ts_now,
                    ),
                )
                if cur_ins.rowcount > 0:
                    inserted += cur_ins.rowcount
                    conn.execute("DELETE FROM archive_batches WHERE wxid = ?", (author,))
        return {
            "status": "ok",
            "inserted": inserted,
            "with_interactions": interactions_enriched,
            "scanned_posts": len(normalized_posts),
        }
    except Exception as exc:
        return {"status": "skipped", "reason": str(exc)[:180], "inserted": 0}
    finally:
        if sns_conn is not None:
            try:
                sns_conn.close()
            except Exception:
                pass


def _sync_worker(
    db_path: pathlib.Path,
    days: float = 2.0,
    max_sessions: int = 150,
    force: bool = False,
) -> dict[str, Any]:
    crm_home = db_path.parent.resolve()
    media_root = (crm_home / "media").resolve()
    voices_root = media_root / "voices"
    exports_root = media_root / "exports"

    now_ts = int(dt.datetime.now().timestamp())
    default_since_ts = now_ts - int(days * 86400)

    try:
        sess_resp = run_weflow_json(["sessions", "-n", str(max_sessions)])
    except Exception as exc:
        return {
            "success": False,
            "coverage": "partial",
            "code": "WEFLOW_SESSIONS_FAILED",
            "error": str(exc),
            "hint": "请确认微信已登录，并在管理员 PowerShell 执行: weflow-cli dbkey --scan --save",
        }

    if isinstance(sess_resp, dict) and not sess_resp.get("success", True):
        return {
            "success": False,
            "coverage": "partial",
            "code": sess_resp.get("code", "KEY_OR_DB_ERROR"),
            "error": sess_resp.get("error", "无法读取微信会话"),
            "hint": "微信密钥可能需刷新，请在管理员 PowerShell 执行: weflow-cli dbkey --scan --save",
        }

    sessions = sess_resp.get("sessions", []) if isinstance(sess_resp, dict) else []
    mods = load_weflow_modules()
    contacts_map = load_detailed_contacts(mods)

    ts_now = crm_db.now_iso()
    contacts_touched = 0
    messages_inserted = 0
    voices_decoded = 0
    voices_undecoded = 0
    skipped_excluded = 0
    export_failures = 0

    cli_bin = find_weflow_cli_bin()

    with closing(crm_db.connect_db(db_path)) as conn:
        window_since_ts = default_since_ts
        prev_sync_row = conn.execute("SELECT value FROM sync_state WHERE key = 'last_sync_iso'").fetchone()
        if prev_sync_row and prev_sync_row[0]:
            try:
                prev_ts = int(dt.datetime.fromisoformat(str(prev_sync_row[0])).timestamp())
                if prev_ts > 0:
                    window_since_ts = min(default_since_ts, max(0, prev_ts - 60))
            except ValueError:
                pass

        private_sessions = [
            s
            for s in sessions
            if is_private_human_chat(str(s.get("username") or ""))
            and int(s.get("lastTimestamp") or s.get("sortTimestamp") or 0) >= window_since_ts
        ]

        for sess in private_sessions:
            wxid = str(sess["username"])
            sess_last_ts = int(sess.get("lastTimestamp") or sess.get("sortTimestamp") or 0)
            cinfo = contacts_map.get(wxid, {})
            remark = cinfo.get("remark") or ""
            nickname = cinfo.get("nickname") or str(sess.get("displayName") or "")
            if nickname == wxid:
                nickname = ""

            existing_row = conn.execute(
                "SELECT wxid, role, is_demo, wx_remark, wx_nickname, locked_fields FROM customers WHERE wxid = ?",
                (wxid,),
            ).fetchone()
            if existing_row and (existing_row["is_demo"] or existing_row["role"] in ("colleague", "ignored")):
                skipped_excluded += 1
                continue

            with conn:
                if not existing_row:
                    conn.execute(
                        """
                        INSERT INTO customers (wxid, role, customer_name, wx_remark, wx_nickname, created_at, updated_at)
                        VALUES (?, 'pending', ?, ?, ?, ?, ?)
                        """,
                        (wxid, remark or nickname, remark, nickname, ts_now, ts_now),
                    )
                else:
                    locked = set(json.loads(existing_row["locked_fields"] or "[]"))
                    new_remark = existing_row["wx_remark"] if "wx_remark" in locked else (remark or existing_row["wx_remark"])
                    new_nick = existing_row["wx_nickname"] if "wx_nickname" in locked else (nickname or existing_row["wx_nickname"])
                    if new_remark != existing_row["wx_remark"] or new_nick != existing_row["wx_nickname"]:
                        conn.execute(
                            "UPDATE customers SET wx_remark = ?, wx_nickname = ?, updated_at = ? WHERE wxid = ?",
                            (new_remark, new_nick, ts_now, wxid),
                        )

            row_max = conn.execute("SELECT COALESCE(MAX(create_time), 0) FROM messages WHERE wxid = ?", (wxid,)).fetchone()
            last_saved_ts = int(row_max[0] or 0)
            if last_saved_ts >= sess_last_ts and not force:
                continue

            if last_saved_ts > 0:
                fetch_from_ts = max(0, last_saved_ts - 60) if not force else min(window_since_ts, max(0, last_saved_ts - 60))
            else:
                fetch_from_ts = window_since_ts
            from_iso = dt.datetime.fromtimestamp(fetch_from_ts).strftime("%Y-%m-%dT%H:%M:%S")

            safe_dir_name = re.sub(r"[^A-Za-z0-9._@-]", "_", wxid) or "unknown_contact"
            talker_export_dir = exports_root / safe_dir_name
            talker_export_dir.mkdir(parents=True, exist_ok=True)
            msg_json_file = talker_export_dir / f"{wxid}_messages.json"
            if msg_json_file.exists():
                msg_json_file.unlink()

            proc = subprocess.run(
                [
                    cli_bin,
                    "export",
                    wxid,
                    "json",
                    "--from",
                    from_iso,
                    "-o",
                    str(talker_export_dir),
                    "--non-interactive",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            if proc.returncode != 0 or not msg_json_file.exists():
                # 若时间窗口内实际无该会话消息，weflow-cli 也会返回非 0（"未找到消息"），区分真错误
                if "未找到消息" not in (proc.stdout or "") and "NO_MESSAGES" not in (proc.stdout or ""):
                    export_failures += 1
                continue

            try:
                exported_raw = json.loads(msg_json_file.read_text(encoding="utf-8"))
            except Exception:
                export_failures += 1
                continue
            finally:
                msg_json_file.unlink(missing_ok=True)
                try:
                    talker_export_dir.rmdir()
                except OSError:
                    pass

            msg_list = exported_raw.get("messages", exported_raw) if isinstance(exported_raw, dict) else exported_raw
            if not isinstance(msg_list, list) or not msg_list:
                continue

            voice_lids = {
                int(m.get("localId") or 0)
                for m in msg_list
                if classify_msg_type(int(m.get("localType") or 0)) == "voice" and int(m.get("localId") or 0) > 0
            }
            voice_blobs = load_voice_blobs_for_talker(mods, wxid, voice_lids) if voice_lids else {}

            new_for_contact = 0
            with conn:
                for m in msg_list:
                    ctime = int(m.get("createTime") or 0)
                    if ctime < fetch_from_ts:
                        continue
                    lid = int(m.get("localId") or 0)
                    sid = str(m.get("serverId") or "").strip()
                    msg_uid = sid if (sid and sid != "0") else f"local_{lid}_{ctime}"
                    raw_type = int(m.get("localType") or 0)
                    mtype = classify_msg_type(raw_type)
                    direction = "me" if int(m.get("isSend") or 0) == 1 else "peer"
                    t_text = dt.datetime.fromtimestamp(ctime).strftime("%Y-%m-%d %H:%M:%S")
                    body = str(m.get("parsedContent") or m.get("content") or "").strip()

                    wav_abs = ""
                    already_has_transcript = "[语音·本机转写" in body or "[语音转写]" in body
                    v_transcribed = 1
                    if mtype == "voice":
                        blob = voice_blobs.get(lid)
                        if blob:
                            wav_target = (voices_root / safe_dir_name / f"{ctime}_{lid}.wav").resolve()
                            if wav_target.is_file() or decode_silk_bytes_to_wav(blob, wav_target):
                                wav_abs = str(wav_target)
                                v_transcribed = 1 if already_has_transcript else 0
                        if not wav_abs and not already_has_transcript:
                            body = "[语音未解码]"

                    cur_ins = conn.execute(
                        """
                        INSERT OR IGNORE INTO messages (
                            wxid, msg_uid, local_id, create_time, time_text,
                            direction, msg_type, raw_type, content,
                            voice_wav_path, voice_transcribed, media_path, archived, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0, ?)
                        """,
                        (
                            wxid,
                            msg_uid,
                            lid,
                            ctime,
                            t_text,
                            direction,
                            mtype,
                            raw_type,
                            body,
                            wav_abs,
                            v_transcribed,
                            ts_now,
                        ),
                    )
                    if cur_ins.rowcount > 0:
                        new_for_contact += 1
                        messages_inserted += 1
                        if wav_abs:
                            voices_decoded += 1
                        elif mtype == "voice" and not already_has_transcript:
                            voices_undecoded += 1

                if new_for_contact > 0:
                    contacts_touched += 1
                    crm_db.refresh_contact_stats(conn, wxid)

        known_wxids = {
            r[0]
            for r in conn.execute(
                "SELECT wxid FROM customers WHERE is_demo = 0 AND role NOT IN ('colleague', 'ignored')"
            ).fetchall()
        }
        sns_result = _sync_moments(
            conn, mods, known_wxids, since_ts=window_since_ts, contacts_map=contacts_map
        )

        coverage = "partial" if (export_failures > 0 or voices_undecoded > 0) else "ok"
        with conn:
            if coverage == "ok":
                conn.execute(
                    "INSERT OR REPLACE INTO sync_state (key, value, updated_at) VALUES ('last_sync_iso', ?, ?)",
                    (ts_now, ts_now),
                )
            conn.execute(
                "INSERT OR REPLACE INTO sync_state (key, value, updated_at) VALUES ('last_attempt_status', ?, ?)",
                (coverage, ts_now),
            )

        pending_voices = conn.execute(
            "SELECT COUNT(*) FROM messages m JOIN customers c USING(wxid) "
            "WHERE c.is_demo=0 AND c.role NOT IN ('colleague','ignored') AND m.msg_type='voice' AND m.voice_transcribed=0"
        ).fetchone()[0]
        pending_archive = conn.execute(
            "SELECT COUNT(DISTINCT wxid) FROM ("
            "SELECT m.wxid FROM messages m JOIN customers c USING(wxid) WHERE m.archived=0 AND c.is_demo=0 AND c.role NOT IN ('colleague','ignored') "
            "UNION "
            "SELECT s.wxid FROM moments s JOIN customers c USING(wxid) WHERE s.archived=0 AND c.is_demo=0 AND c.role NOT IN ('colleague','ignored')"
            ")"
        ).fetchone()[0]

    return {
        "success": True,
        "coverage": coverage,
        "window_days": days,
        "private_sessions_scanned": len(private_sessions),
        "skipped_excluded_contacts": skipped_excluded,
        "contacts_with_new_messages": contacts_touched,
        "messages_inserted": messages_inserted,
        "voices_decoded_to_wav": voices_decoded,
        "voices_undecoded": voices_undecoded,
        "moments_sync": sns_result,
        "export_failures": export_failures,
        "next_actions": {
            "pending_voices_to_transcribe": pending_voices,
            "pending_contacts_to_archive": pending_archive,
        },
    }


def sync_from_wechat(
    db: str | pathlib.Path | None = None,
    days: float = 2.0,
    max_sessions: int = 150,
    force: bool = False,
) -> dict[str, Any]:
    """供外部进程或 web_server 调用；若当前不在 weflow-cli venv 中则自动用 venv 子进程执行以确保 sqlcipher3/pysilk 可用。"""
    db_path = crm_db.resolve_db_path(str(db) if db else None)
    if (
        VENV_PYTHON.is_file()
        and os.environ.get("XIAOMI_CRM_IN_VENV") != "1"
        and pathlib.Path(sys.executable).resolve() != VENV_PYTHON.resolve()
    ):
        env = os.environ.copy()
        env["XIAOMI_CRM_IN_VENV"] = "1"
        cmd = [
            str(VENV_PYTHON),
            str(pathlib.Path(__file__).resolve()),
            "--db",
            str(db_path),
            "--days",
            str(days),
            "--max-sessions",
            str(max_sessions),
        ]
        if force:
            cmd.append("--force")
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        out = (proc.stdout or "").strip()
        for idx, ch in enumerate(out):
            if ch == "{":
                try:
                    return json.loads(out[idx:])
                except json.JSONDecodeError:
                    continue
        return {
            "success": False,
            "coverage": "partial",
            "error": (proc.stderr or out or "微信同步子进程异常")[:300],
            "hint": "请在管理员 PowerShell 运行: weflow-cli dbkey --scan --save",
        }

    return _sync_worker(db_path, days=days, max_sessions=max_sessions, force=force)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass
    p = argparse.ArgumentParser(description="从本机个人微信增量采集私聊、SILK 语音与朋友圈至 CRM SQLite")
    p.add_argument("--db", default=None, help="SQLite 数据库路径（默认 ~/.xiaomi-crm/crm.db）")
    p.add_argument("--days", type=float, default=2.0, help="回溯同步天数窗口（默认最近 2 天）")
    p.add_argument("--max-sessions", type=int, default=150, help="最多扫描最近多少个微信会话（默认 150）")
    p.add_argument("--force", action="store_true", help="忽略本地最新时间戳缓存，强制复查时间窗口")
    args = p.parse_args(argv)
    res = sync_from_wechat(db=args.db, days=args.days, max_sessions=args.max_sessions, force=args.force)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("success") else 1


if __name__ == "__main__":
    sys.exit(main())
