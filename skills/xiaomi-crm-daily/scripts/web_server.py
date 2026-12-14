#!/usr/bin/env python3
"""小米汽车销售本地 CRM 控制台，仅在本机回环地址提供 UI 和同源 JSON API。"""
from __future__ import annotations

import argparse
import datetime as dt
import hmac
import ipaddress
import json
import os
import pathlib
import re
import shutil
import socket
import sqlite3
import sys
import threading
import tempfile
import urllib.parse
import uuid
import webbrowser
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator

THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))
import cloud_sync  # noqa: E402
import crm_db  # noqa: E402

UI_HTML_PATH = THIS_DIR.parent / "ui" / "index.html"
SECRET_KEYS = {"notion_token", "feishu_app_secret", "feishu_app_token"}
PRIVACY_KEYS = {"cloud_include_raw", "cloud_include_persona", "cloud_include_wxid"}
SWITCH_KEYS = PRIVACY_KEYS | {"notion_auto_push", "feishu_auto_push"}
ALLOWED_SETTING_KEYS = SECRET_KEYS | SWITCH_KEYS | {"notion_parent_page_id", "feishu_app_id"}
# 建表后由云端模块维护，不允许面板回填覆盖目标表或注入外部链接。
BINDING_KEYS = {"notion_customers_db_id", "notion_tasks_db_id", "feishu_customers_table_id", "feishu_tasks_table_id"}
FEISHU_LINK = "/api/cloud/feishu/open"
LINK_KEY = os.urandom(32)
ROLES = ("customer", "colleague", "ignored", "pending", "unknown")
TASK_STATUSES = ("待处理", "暂缓", "已完成", "已取消")
TASK_FIELDS = {"priority", "suggested_action", "followup_date", "followup_time_label", "status", "suggested_script", "trigger_reason"}
MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}
CLOUD_LOCK = threading.Lock()


class ApiError(Exception):
    """只有本模块构造的错误文案可以原样返回浏览器。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _date(value: Any, *, allow_empty: bool = False) -> str:
    if allow_empty and value == "":
        return ""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return dt.date.fromisoformat(value).isoformat()
        except ValueError:
            pass
    raise ApiError("日期必须是有效的 YYYY-MM-DD")


def _loopback(host: str) -> str:
    if host.lower() == "localhost":
        return "127.0.0.1"
    if "%" not in host:
        try:
            addr = ipaddress.ip_address(host)
            if addr.is_loopback:
                return str(addr)
        except ValueError:
            pass
    raise ValueError("仅允许本机回环地址（127.0.0.1、localhost 或 ::1）")


def _authority(host: str, port: int) -> str:
    name = f"[{host}]" if ":" in host else host
    return name if port == 80 else f"{name}:{port}"


def _cloud_url(url: str, provider: str) -> str:
    domains = ("notion.so", "notion.site", "notion.com") if provider == "notion" else ("feishu.cn", "larksuite.com")
    try:
        parsed = urllib.parse.urlsplit(url)
        if (url.isascii() and not re.search(r"[\s\\\x00-\x1f]", url) and parsed.scheme == "https"
                and any(parsed.netloc == d or parsed.netloc.endswith("." + d) for d in domains)
                and not parsed.username and not parsed.password):
            return url
    except ValueError:
        pass
    return ""


def _feishu_link(cfg: dict[str, str]) -> str:
    url = _cloud_url(cfg.get("feishu_app_url", ""), "feishu")
    token = cfg.get("feishu_app_token", "")
    return url if token and cloud_sync.extract_feishu_app_token(url) == token else ""


def _cloud_state(cfg: dict[str, str]) -> dict[str, Any]:
    required = {
        "notion": ("token", "customers_db_id", "tasks_db_id"),
        "feishu": ("app_id", "app_secret", "app_token", "customers_table_id", "tasks_table_id"),
    }
    state: dict[str, Any] = {}
    for provider, fields in required.items():
        state[f"{provider}_ready"] = all(cfg.get(f"{provider}_{key}", "").strip() for key in fields)
        state[f"{provider}_auto_push"] = cfg.get(f"{provider}_auto_push") == "1"
        state[f"{provider}_last_sync_at"] = cfg.get(f"{provider}_last_sync_at", "")
        # 第三方错误可能包含客户名、请求 URL 和凭据，不原样转发。
        state[f"{provider}_last_error"] = "上次推送有异常，请检查授权、表绑定和待推记录" if cfg.get(f"{provider}_last_error") else ""
    for key in ("notion_customers_url", "notion_tasks_url"):
        state[key] = _cloud_url(cfg.get(key, ""), "notion")
    # 飞书链接路径本身就包含 AppToken，设置表单只能看到本地跳转地址。
    state["feishu_app_url"] = FEISHU_LINK if _feishu_link(cfg) else ""
    return state


def _base_alias(cfg: dict[str, str]) -> str:
    # 前端要求链接与输入框标识一致；用进程内别名关联两者，更换目标后旧链接失效。
    token = cfg.get("feishu_app_token", "").encode()
    return "****" + hmac.digest(LINK_KEY, token, "sha256").hex()[:16]


def _public_settings(cfg: dict[str, str], origin: str) -> dict[str, Any]:
    result = _cloud_state(cfg)
    for key in ALLOWED_SETTING_KEYS | BINDING_KEYS:
        if key in SECRET_KEYS:
            configured = bool(cfg.get(key, "").strip())
            result[key] = "••••••••" if configured else ""
            result[f"{key}_configured"] = configured
        elif key in SWITCH_KEYS:
            result[key] = "1" if cfg.get(key) == "1" else "0"
        else:
            result[key] = cfg.get(key, "")
    if result["feishu_app_url"]:
        alias = _base_alias(cfg)
        result["feishu_app_token"] = alias
        result["feishu_app_url"] = f"{origin}{FEISHU_LINK}/{alias}"
    return result


def _cloud_errors(result: dict[str, Any]) -> int:
    errors = result.get("errors")
    if isinstance(errors, list) and errors:
        return len(errors)
    return int(bool(errors or result.get("error") or not result.get("success")))


def _record_push_results(path: pathlib.Path, results: dict[str, Any]) -> None:
    # 只保存失败标记。第三方原始报错既不进配置，也不回传前端。
    updates = {f"{k}_last_error": "failed" if _cloud_errors(v) else ""
               for k, v in results.items() if k in ("notion", "feishu") and isinstance(v, dict)}
    if updates:
        with closing(crm_db.connect_db(path)) as conn:
            crm_db.set_settings(conn, updates)


def _task_history(conn: sqlite3.Connection, view: str, search: str) -> list[dict[str, Any]]:
    # CLI 排除已取消；Web 的暂缓/已取消页共用 all_tasks，分状态限量避免历史任务挤掉恢复入口。
    statuses = {"paused": ("暂缓",), "cancelled": ("已取消",)}.get(view, TASK_STATUSES)
    kw = f"%{search.strip()}%"
    items = []
    for status in statuses:
        rows = conn.execute("""
            SELECT t.*, c.customer_code, c.wx_remark, c.intent_model, c.intent_color, c.intent_level,
                   c.sales_stage, c.awaiting_reply_status, c.last_contact_at,
                   c.persona_tags, c.comm_habits, c.hobbies_interests,
                   c.social_relations, c.moments_profile, c.moments_insights
              FROM followup_tasks t JOIN customers c USING (wxid)
             WHERE c.role='customer' AND t.status=? AND
                   (t.customer_name LIKE ? OR t.suggested_action LIKE ? OR c.wx_remark LIKE ? OR c.intent_model LIKE ?)
             ORDER BY CASE WHEN t.status IN ('已完成','已取消') THEN t.updated_at END DESC,
                      CASE t.priority WHEN '🔴 高' THEN 0 WHEN '🟡 中' THEN 1 ELSE 2 END,
                      t.followup_date, t.id DESC LIMIT 200
        """, (status, kw, kw, kw, kw))
        items.extend(dict(row) for row in rows)
    return items


def _customer_changes(row: sqlite3.Row, fields: dict[str, Any]) -> dict[str, Any]:
    """全表单回填不算人工修改；显式分拣例外，即使角色不变也确认角色锁。任务推导摘要字段不写入人工锁。"""
    changes = {k: v for k, v in fields.items() if v != row[k]}
    locks = set(json.loads(row["locked_fields"]))
    derived_summary = {"next_followup_at", "next_followup_label", "ai_suggestion"}
    updated = (locks - derived_summary) | (changes.keys() - derived_summary)
    if "role" in changes or fields.keys() == {"role"}:
        if fields["role"] in ("pending", "unknown"):
            updated.discard("role")
        else:
            updated.add("role")
    if updated != locks:
        changes["locked_fields"] = json.dumps(sorted(updated), ensure_ascii=False)
    return changes


def _update_customer(conn: sqlite3.Connection, row: sqlite3.Row, fields: dict[str, Any]) -> bool:
    changes = _customer_changes(row, fields)
    if not changes:
        return False
    wxid = row["wxid"]
    is_customer = fields.get("role", row["role"]) == "customer"
    schedule_changed = "next_followup_at" in changes or "next_followup_label" in changes
    if schedule_changed and not is_customer:
        raise ApiError("请先将联系人确认为客户再安排跟进")
    # 摘要由任务推导，不把整张表单里回填的 AI 日期直接写成新的人工任务。
    date = changes.pop("next_followup_at", row["next_followup_at"])
    if "next_followup_label" in changes and not date and not row["next_followup_at"]:
        raise ApiError("请先填写跟进日期")
    label = changes.pop("next_followup_label", "" if date != row["next_followup_at"] else row["next_followup_label"])
    changes["updated_at"] = crm_db.now_iso()
    cols = ", ".join(f"{k} = ?" for k in changes)
    conn.execute(f"UPDATE customers SET {cols} WHERE wxid = ?", [*changes.values(), wxid])
    if schedule_changed:
        action = fields.get("ai_suggestion", row["ai_suggestion"]) or "人工安排跟进"
        crm_db.sync_manual_followup(conn, wxid, date, label, action)
    elif is_customer and row["role"] != "customer":
        crm_db.refresh_next_followup(conn, wxid)
    elif is_customer and changes.get("ai_suggestion") and date:
        # 单改档案的下一步建议时，优先同步当前摘要对应的人工任务，若顶层为 AI/普通任务则原位更新并加锁。
        cur = conn.execute("""
            UPDATE followup_tasks SET suggested_action=?, is_locked=1, updated_at=?
             WHERE wxid=? AND source='manual' AND task_key='profile' AND status='待处理'
               AND followup_date=? AND suggested_action=? AND followup_time_label=?
        """, (changes["ai_suggestion"], changes["updated_at"], wxid, date, row["ai_suggestion"], label))
        if not cur.rowcount:
            conn.execute("""
                UPDATE followup_tasks SET suggested_action=?, is_locked=1, updated_at=?
                 WHERE id = (
                     SELECT id FROM followup_tasks
                      WHERE wxid=? AND status='待处理' AND followup_date=? AND suggested_action=? AND source != 'rule'
                      ORDER BY CASE priority WHEN '🔴 高' THEN 0 WHEN '🟡 中' THEN 1 ELSE 2 END, id LIMIT 1
                 )
            """, (changes["ai_suggestion"], changes["updated_at"], wxid, date, row["ai_suggestion"]))
    return True


class CrmRequestHandler(BaseHTTPRequestHandler):
    db_path: pathlib.Path
    demo_only = False

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(crm_db.connect_db(self.db_path)) as conn, conn:
            # 先锁再读，避免并发分拣/表单保存/任务更新时丢失锁或覆盖摘要。
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; connect-src 'self'; form-action 'none'")
        super().end_headers()

    def _send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _check_request(self) -> None:
        # 不信任 Host 派生出来的 Origin；二者必须同时匹配实际监听地址和端口。
        host, port = self.server.server_address[:2]
        authority = self.headers.get("Host", "").lower()
        site = self.headers.get("Sec-Fetch-Site", "none")
        if (not ipaddress.ip_address(host).is_loopback or not ipaddress.ip_address(self.client_address[0]).is_loopback
                or len(self.headers.get_all("Host", [])) != 1
                or authority not in {_authority(host, port), _authority("localhost", port)}
                or site not in ("none", "same-origin")):
            raise ApiError("仅允许本机同源请求", 403)
        expected = "http://" + authority
        for origin in self.headers.get_all("Origin", []):
            if origin.lower() != expected:
                raise ApiError("拒绝跨源请求", 403)
        for ref in self.headers.get_all("Referer", []):
            if not ref.lower().startswith(expected + "/"):
                raise ApiError("拒绝跨源请求", 403)
        if self.command in ("POST", "PATCH") and (
            len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json"
        ):
            raise ApiError("仅接受 application/json", 415)

    def _read_json_body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            raise ApiError("不支持此请求编码")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 1024 * 1024:
            raise ApiError("请求体长度超限", 413)
        if not length:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ApiError("请求体不完整")
        body = json.loads(raw.decode("utf-8"))
        if not isinstance(body, dict):
            raise ApiError("需要 JSON 对象")
        return body

    def _trigger_bg_cloud_push(self) -> None:
        if self.demo_only:
            return
        path = self.db_path

        def push() -> None:
            with CLOUD_LOCK:
                _record_push_results(path, crm_db.maybe_auto_cloud_push(path))

        threading.Thread(target=push, daemon=True).start()

    def _dispatch(self) -> None:
        try:
            self._check_request()
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.netloc or parsed.scheme:
                raise ApiError("不接受绝对地址", 403)
            if self.command == "GET":
                result = self._get(parsed.path, urllib.parse.parse_qs(parsed.query))
            else:
                result = self._change(parsed.path, self._read_json_body())
            if result is not None:
                self._send_json(result)
        except ApiError as exc:
            self._send_json({"success": False, "error": str(exc)}, exc.status)
        except (ValueError, TypeError, OverflowError):
            self._send_json({"success": False, "error": "请求参数或 JSON 格式错误"}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self._send_json({"success": False, "error": "本地操作失败，请刷新后重试"}, 500)

    do_GET = do_POST = do_PATCH = do_DELETE = do_OPTIONS = _dispatch

    def _get(self, path: str, qs: dict[str, list[str]]) -> dict[str, Any] | None:
        if path in ("/", "/index.html"):
            if not UI_HTML_PATH.is_file():
                raise ApiError("UI file missing", 404)
            self._send_file(UI_HTML_PATH, "text/html; charset=utf-8")
            return None
        if path == "/api/wechat/health":
            if self.demo_only:
                return {"healthy": False, "label": "独立演示模式"}
            import weflow_bridge
            return weflow_bridge.check_wechat_health()
        with self._db() as conn:
            if path == "/api/overview":
                return self._handle_overview(conn)
            if path == "/api/triage":
                return self._handle_triage_list(conn)
            if path.startswith("/api/views/"):
                view = path.removeprefix("/api/views/").strip("/")
                search = qs.get("q", [""])[0]
                if view in ("all_tasks", "paused", "cancelled"):
                    items = _task_history(conn, view, search)
                else:
                    items = crm_db.query_view(conn, view, search=search)
                return {"success": True, "view": view, "count": len(items), "items": items}
            if path.startswith("/api/customers/"):
                wxid = urllib.parse.unquote(path.removeprefix("/api/customers/").strip("/"))
                return self._handle_customer_detail(conn, wxid)
            if path.startswith("/api/media/"):
                msg_id = int(path.removeprefix("/api/media/").strip("/"))
                kind = qs.get("kind", ["voice"])[0]
                row = conn.execute("SELECT voice_wav_path, media_path FROM messages WHERE id = ?", (msg_id,)).fetchone()
                target = self._media_path(row, kind) if row else None
                if not target:
                    raise ApiError("未找到媒体文件", 404)
            elif path == "/api/settings":
                origin = "http://" + self.headers["Host"].lower()
                return {"success": True, "settings": _public_settings(crm_db.get_settings(conn), origin)}
            elif path == FEISHU_LINK or path.startswith(FEISHU_LINK + "/"):
                cfg = crm_db.get_settings(conn)
                link = _feishu_link(cfg)
                if not link or path not in (FEISHU_LINK, f"{FEISHU_LINK}/{_base_alias(cfg)}"):
                    raise ApiError("未绑定飞书表格", 404)
                self.send_response(302)
                self.send_header("Location", link)
                self.end_headers()
                return None
            else:
                raise ApiError("接口不存在", 404)
        self._send_file(target, "audio/wav" if kind == "voice" else MEDIA_TYPES[target.suffix.lower()])
        return None

    def _change(self, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
        if self.demo_only and path.startswith(('/api/inbox/', '/api/wechat/', '/api/cloud/', '/api/settings')):
            raise ApiError('独立演示模式不连接真实服务，不保存设置')
        if self.command == "POST":
            if path == '/api/wechat/sync':
                import weflow_bridge
                days = max(0.05, min(30.0, float(body.get('days') or 2.0)))
                summary = weflow_bridge.sync_from_wechat(db=self.db_path, days=days)
                if not summary.get('success'):
                    raise ApiError(summary.get('hint') or summary.get('error') or '微信同步失败，请刷新密钥后重试', 422)
                return summary
            if path == '/api/inbox/sync':
                # No path from the HTTP request: only the configured CRM inbox is visible here.
                import sync_wechat
                summary = sync_wechat.sync_inbox(db=self.db_path)
                if not summary['success']:
                    raise ApiError(f"收件箱有未处理文件，已导入 {summary['messages_inserted']} 条。请检查文件格式与附件后重试。", 422)
                return {k:v for k,v in summary.items() if k != 'errors'}
            if path == "/api/tasks":
                return self._handle_create_task(body)
            if path == "/api/triage/batch":
                return self._handle_triage_batch(body)
            if path == "/api/settings":
                return self._handle_save_settings(body)
            if path == "/api/demo/seed":
                # seed 会替换同名行并级联清除任务，禁止重复载入或覆盖同 ID 的真实客户。
                with self._db() as conn:
                    if conn.execute("SELECT 1 FROM customers WHERE is_demo=1 OR wxid GLOB 'demo_wxid_*' LIMIT 1").fetchone():
                        raise ApiError("演示客户已存在或编号冲突，未覆盖现有数据", 409)
                return crm_db.seed_demo_data(self.db_path)
            if path == "/api/demo/clear":
                return crm_db.clear_demo_data(self.db_path)
            match = re.fullmatch(r"/api/cloud/(notion|feishu)/(init|sync)", path)
            if match:
                self._handle_cloud(*match.groups(), body)
                return None
        if self.command in ("PATCH", "DELETE") and path.startswith("/api/tasks/"):
            task_id = int(path.removeprefix("/api/tasks/").strip("/"))
            # 兼容旧面板的删除按钮，改为可恢复的取消，保留 ID、来源和同步游标。
            return self._handle_update_task(task_id, {"status": "已取消"} if self.command == "DELETE" else body)
        if self.command == "PATCH":
            if path.startswith("/api/customers/"):
                wxid = urllib.parse.unquote(path.removeprefix("/api/customers/").strip("/"))
                return self._handle_update_customer(wxid, body)
            if path.startswith("/api/commitments/"):
                commitment_id = int(path.removeprefix("/api/commitments/").strip("/"))
                return self._handle_commitment(commitment_id, body)
        raise ApiError("接口不存在", 404)

    def _handle_overview(self, conn: sqlite3.Connection) -> dict[str, Any]:
        today = crm_db.today_str()
        stale_ts = int(dt.datetime.now().timestamp()) - 7 * 86400
        counts = dict(conn.execute("""
            SELECT COUNT(*) FILTER (WHERE status='待处理' AND followup_date = ?) AS today,
                   COUNT(*) FILTER (WHERE status='待处理' AND followup_date < ?) AS overdue,
                   COUNT(*) FILTER (WHERE status='已完成') AS completed,
                   COUNT(*) FILTER (WHERE status='暂缓') AS paused,
                   COUNT(*) FILTER (WHERE status='已取消') AS cancelled,
                   COUNT(*) AS all_tasks
              FROM followup_tasks JOIN customers USING (wxid) WHERE role='customer'
        """, (today, today)).fetchone())
        counts.update(conn.execute("""
            SELECT COUNT(*) AS customers,
                   COUNT(*) FILTER (WHERE intent_level IN ('S', 'A') AND sales_stage NOT IN ('已交付', '暂缓或战败')) AS high_intent,
                   COUNT(*) FILTER (WHERE last_contact_ts > 0 AND last_contact_ts <= ? AND sales_stage NOT IN ('已交付', '暂缓或战败')) AS stale_7d,
                   COUNT(*) FILTER (WHERE awaiting_reply_status='等待客户回复' AND sales_stage NOT IN ('已交付', '暂缓或战败')) AS awaiting_customer,
                   COUNT(*) FILTER (WHERE sales_stage NOT IN ('已交付', '暂缓或战败') AND ((test_drive_status='已预约试驾' AND (scheduled_test_drive_at='' OR scheduled_test_drive_at >= ?)) OR (scheduled_test_drive_at != '' AND scheduled_test_drive_at >= ?))) AS upcoming_test_drive
              FROM customers WHERE role='customer'
        """, (stale_ts, today, today)).fetchone())
        counts.update(conn.execute("""
            SELECT COUNT(*) FILTER (WHERE role IN ('pending','unknown')) AS pending,
                   COUNT(*) FILTER (WHERE role IN ('colleague','ignored')) AS excluded,
                   COUNT(*) FILTER (WHERE is_demo=1) AS demo_rows FROM customers
        """).fetchone())
        counts["colleagues"] = counts["excluded"]
        pipeline = dict(conn.execute("""
            SELECT COUNT(*) FILTER (WHERE voice_transcribed=0 AND voice_wav_path!='') AS pending_voices,
                   COUNT(*) FILTER (WHERE archived=0) AS unarchived_messages
              FROM messages m JOIN customers c USING (wxid) WHERE c.role='customer' AND c.is_demo=0 AND m.is_demo=0
        """).fetchone())
        pipeline["unarchived_moments"] = conn.execute(
            "SELECT COUNT(*) FROM moments s JOIN customers c USING (wxid) WHERE c.role='customer' AND c.is_demo=0 AND s.is_demo=0 AND s.archived=0"
        ).fetchone()[0]
        for key in ("notion_dirty", "feishu_dirty"):
            pipeline[key] = conn.execute(f"""
                SELECT (SELECT COUNT(*) FROM customers WHERE role='customer' AND is_demo=0 AND {key}=1) +
                       (SELECT COUNT(*) FROM followup_tasks t JOIN customers c USING (wxid)
                         WHERE c.role='customer' AND c.is_demo=0 AND t.is_demo=0 AND t.{key}=1)
            """).fetchone()[0]
        sync_row = conn.execute("SELECT updated_at FROM sync_state WHERE key='last_attempt_status'").fetchone()
        return {
            "success": True, "today": today, "last_sync_at": sync_row[0] if sync_row else "尚未同步",
            "counts": counts, "pipeline": pipeline, "cloud": _cloud_state(crm_db.get_settings(conn)),
            "demo_only": self.demo_only,
            "workflow": crm_db.workflow_summary(conn),
            "commitments": crm_db.get_commitments(conn),
        }

    def _handle_customer_detail(self, conn: sqlite3.Connection, wxid: str) -> dict[str, Any]:
        cust = conn.execute("SELECT * FROM customers WHERE wxid = ?", (wxid,)).fetchone()
        if not cust:
            raise ApiError("未找到该联系人", 404)
        msgs = conn.execute("""
            SELECT id, time_text, direction, msg_type, content, voice_wav_path, voice_transcribed, media_path
              FROM messages WHERE wxid = ? ORDER BY create_time DESC, id DESC LIMIT 60
        """, (wxid,)).fetchall()
        messages = []
        for m in reversed(msgs):
            d = dict(m)
            d["voice_url"] = f"/api/media/{m['id']}?kind=voice" if self._media_path(m, "voice") else ""
            d["image_url"] = f"/api/media/{m['id']}?kind=media" if self._media_path(m, "media") else ""
            del d["voice_wav_path"], d["media_path"]
            messages.append(d)
        moments = []
        for r in conn.execute(
            "SELECT id, time_text, content, comments_json, media_json FROM moments WHERE wxid = ? ORDER BY create_time DESC LIMIT 25",
            (wxid,),
        ):
            item = dict(r)
            item["interactions"] = crm_db.parse_moment_interactions(r["comments_json"])
            moments.append(item)
        long_term_stats = crm_db.compute_customer_long_term_stats(conn, wxid)
        tasks, commitments = [], []
        if cust["role"] == "customer":
            tasks = [dict(r) for r in conn.execute("""
                SELECT * FROM followup_tasks WHERE wxid = ?
                 ORDER BY CASE status WHEN '待处理' THEN 0 ELSE 1 END, followup_date ASC, id DESC
            """, (wxid,))]
            commitments = crm_db.get_commitments(conn, wxid)
        return {"success": True, "customer": dict(cust), "long_term_stats": long_term_stats,
                "messages": messages, "moments": moments, "tasks": tasks, "commitments": commitments}

    def _media_path(self, row: sqlite3.Row, kind: str) -> pathlib.Path | None:
        if kind not in ("media", "voice"):
            return None
        raw = row["voice_wav_path" if kind == "voice" else "media_path"]
        if not raw:
            return None
        root = self.db_path.parent.resolve() / "media"
        path = pathlib.Path(raw)
        if not path.is_relative_to(root) or path.suffix.lower() not in ((".wav",) if kind == "voice" else MEDIA_TYPES):
            return None
        return path if path.resolve() == path and path.is_file() else None

    def _send_file(self, path: pathlib.Path, mime: str) -> None:
        with path.open("rb") as stream:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile)

    def _handle_update_customer(self, wxid: str, body: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        for key in crm_db.CUSTOMER_UPDATABLE_FIELDS:
            if key not in body:
                continue
            value = body[key]
            if key in ("next_followup_at", "scheduled_test_drive_at"):
                fields[key] = _date(value, allow_empty=True)
            elif key == "role" and value not in ROLES:
                raise ApiError("非法联系人角色")
            elif key == "last_contact_ts":
                fields[key] = int(value)
            elif isinstance(value, str):
                fields[key] = value.strip()
            elif value is not None:
                raise ApiError("客户字段必须为文本")
        with self._db(write=True) as conn:
            row = conn.execute("SELECT * FROM customers WHERE wxid=?", (wxid,)).fetchone()
            if not row:
                raise ApiError("未找到该联系人", 404)
            updated = _update_customer(conn, row, fields)
        if updated and fields.get("role", row["role"]) == "customer":
            self._trigger_bg_cloud_push()
        return {"success": True, "updated": int(updated)}

    def _handle_triage_list(self, conn: sqlite3.Connection) -> dict[str, Any]:
        rows = [dict(r) for r in conn.execute("""
            SELECT *, (SELECT COUNT(*) FROM messages WHERE messages.wxid=customers.wxid) AS msg_count
              FROM customers WHERE role IN ('pending', 'unknown') ORDER BY last_contact_ts DESC, updated_at DESC
        """)]
        for item in rows:
            item["recent_messages"] = [dict(m) for m in conn.execute("""
                SELECT time_text, direction, msg_type, content FROM messages
                 WHERE wxid = ? ORDER BY create_time DESC, id DESC LIMIT 4
            """, (item["wxid"],))][::-1]
        return {"success": True, "count": len(rows), "items": rows}

    def _handle_triage_batch(self, body: dict[str, Any]) -> dict[str, Any]:
        wxids, role = body.get("wxids"), body.get("role")
        if (not isinstance(wxids, list) or not wxids or role not in ROLES
                or not all(isinstance(x, str) and x.strip() for x in wxids)):
            raise ApiError("需要非空 wxids 列表与合法 role")
        updated = 0
        with self._db(write=True) as conn:
            for wxid in dict.fromkeys(x.strip() for x in wxids):
                row = conn.execute("SELECT * FROM customers WHERE wxid=?", (wxid,)).fetchone()
                if row:
                    updated += _update_customer(conn, row, {"role": role})
        if updated and role == "customer":
            self._trigger_bg_cloud_push()
        return {"success": True, "updated": updated, "role": role}

    def _handle_create_task(self, body: dict[str, Any]) -> dict[str, Any]:
        for key in (TASK_FIELDS | {"wxid", "customer_name"}) & body.keys():
            if not isinstance(body[key], str):
                raise ApiError("任务字段必须为文本")
        wxid = body.get("wxid", "").strip()
        action = body.get("suggested_action", "").strip()
        if not wxid or not action:
            raise ApiError("缺少客户 wxid 或建议行动")
        if body.get("status", "待处理") != "待处理":
            raise ApiError("新任务状态必须为待处理")
        today = crm_db.today_str()
        date = _date(body.get("followup_date", today))
        label = body.get("followup_time_label") or ("今天" if date == today else date)
        ts = crm_db.now_iso()
        with self._db(write=True) as conn:
            cust = conn.execute("SELECT * FROM customers WHERE wxid=? AND role='customer'", (wxid,)).fetchone()
            if not cust:
                raise ApiError("请先将联系人确认为客户")
            name = body.get("customer_name") or cust["customer_name"] or cust["wx_remark"] or cust["customer_code"]
            cur = conn.execute("""
                INSERT INTO followup_tasks (
                    wxid, customer_name, priority, suggested_action, followup_date, followup_time_label,
                    status, suggested_script, trigger_reason, batch_date, source, task_key, is_locked, status_dirty,
                    notion_dirty, feishu_dirty, is_demo, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, '待处理', ?, ?, ?, 'manual', ?, 1, 1, 1, 1, ?, ?, ?)
            """, (wxid, name, body.get("priority") or "🟡 中", action, date, label, body.get("suggested_script") or "",
                  body.get("trigger_reason") or "人工新建跟进任务", today, "manual:" + uuid.uuid4().hex, cust["is_demo"], ts, ts))
            crm_db.refresh_next_followup(conn, wxid)
        self._trigger_bg_cloud_push()
        return {"success": True, "id": cur.lastrowid}

    def _handle_update_task(self, task_id: int, body: dict[str, Any]) -> dict[str, Any]:
        fields = {k: v for k, v in body.items() if k in TASK_FIELDS}
        if "followup_date" in fields:
            _date(fields["followup_date"])
        if "status" in fields and fields["status"] not in TASK_STATUSES:
            raise ApiError("非法任务状态")
        if not all(isinstance(v, str) for v in fields.values()) or not fields.get("suggested_action", "-").strip():
            raise ApiError("任务字段必须为文本且建议行动不能为空")
        with self._db(write=True) as conn:
            row = conn.execute("""
                SELECT t.* FROM followup_tasks t JOIN customers USING (wxid) WHERE t.id=? AND role='customer'
            """, (task_id,)).fetchone()
            if not row:
                raise ApiError("未找到有效客户的任务", 404)
            changes = {k: v.strip() for k, v in fields.items() if v.strip() != row[k]}
            if not changes:
                return {"success": True, "updated": 0}
            if "status" in changes:
                changes["status_dirty"] = 1
            if "followup_date" in changes:
                date = changes["followup_date"]
                # 承诺任务由 task_commitment_state 触发器同步日期及状态，保留截止时分或独立时刻说明。
                old_label = str(row["followup_time_label"] or "").strip()
                if "followup_time_label" in changes and changes["followup_time_label"]:
                    pass
                elif old_label.startswith(row["followup_date"]):
                    changes["followup_time_label"] = date + old_label[10:]
                elif re.fullmatch(r"\d{1,2}:\d{2}", old_label):
                    changes["followup_time_label"] = old_label
                else:
                    changes["followup_time_label"] = changes.get("followup_time_label") or date
            changes.update(is_locked=1, notion_dirty=1, feishu_dirty=1, updated_at=crm_db.now_iso())
            cols = ", ".join(f"{k} = ?" for k in changes)
            conn.execute(f"UPDATE followup_tasks SET {cols} WHERE id = ?", [*changes.values(), task_id])
            crm_db.refresh_next_followup(conn, row["wxid"])
        self._trigger_bg_cloud_push()
        return {"success": True, "updated": 1}

    def _handle_commitment(self, commitment_id: int, body: dict[str, Any]) -> dict[str, Any]:
        status = body.get("status")
        if status not in ("已履行", "已取消"):
            raise ApiError("承诺状态必须为已履行或已取消")
        with self._db(write=True) as conn:
            row = conn.execute("""
                SELECT 1 FROM commitments JOIN customers USING (wxid)
                 WHERE commitments.id=? AND role='customer' AND status='待履行'
            """, (commitment_id,)).fetchone()
            if not row or not crm_db.set_commitment_status(conn, commitment_id, status):
                raise ApiError("未找到待处理的客户承诺", 404)
        self._trigger_bg_cloud_push()
        return {"success": True, "updated": 1}

    def _handle_save_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        clean: dict[str, str] = {}
        with self._db(write=True) as conn:
            cfg = crm_db.get_settings(conn)
            for key, value in body.items():
                if key not in ALLOWED_SETTING_KEYS or value is None:
                    continue
                if key in SWITCH_KEYS:
                    if isinstance(value, bool):
                        value = "1" if value else "0"
                    elif str(value) not in ("0", "1"):
                        raise ApiError("开关只接受布尔值或 0/1")
                    value = str(value)
                elif not isinstance(value, str):
                    raise ApiError("云端配置必须为文本")
                else:
                    value = value.strip()
                    if key == "feishu_app_token" and value == "":
                        if cfg.get("feishu_app_token"):
                            for binding in ("feishu_app_token", "feishu_app_url", "feishu_customers_table_id", "feishu_tasks_table_id"):
                                clean[binding] = ""
                        continue
                    if not value or "•" in value or "****" in value:
                        continue
                    if key == "notion_parent_page_id":
                        value = cloud_sync.extract_notion_id(value)
                        if cfg.get(key) and value != cfg[key]:
                            for binding in ('notion_customers_db_id','notion_tasks_db_id','notion_customers_url','notion_tasks_url'):
                                clean[binding] = ''
                    if key == "feishu_app_token":
                        if value in (FEISHU_LINK, cfg.get("feishu_app_url")):
                            continue
                        link = _cloud_url(value, "feishu")
                        if "://" in value and not link:
                            raise ApiError("请提供飞书多维表格的 HTTPS 链接")
                        value = cloud_sync.extract_feishu_app_token(value)
                        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
                            raise ApiError("飞书表格链接或 AppToken 格式错误")
                        if value != cfg.get(key):
                            # 显式更换 Base 后，旧链接和旧表 ID 不可继续用于推送。
                            clean["feishu_app_url"] = link
                            for binding in ("feishu_customers_table_id", "feishu_tasks_table_id"):
                                if cfg.get(binding):
                                    clean[binding] = ""
                        elif link:
                            clean["feishu_app_url"] = link
                if value and value != cfg.get(key):
                    clean[key] = value
            if clean:
                if any(k in clean for k in PRIVACY_KEYS):
                    conn.execute("UPDATE customers SET notion_dirty=1,feishu_dirty=1 WHERE role='customer' AND is_demo=0")
                    conn.execute("UPDATE followup_tasks SET notion_dirty=1,feishu_dirty=1 WHERE is_demo=0")
                crm_db.set_settings(conn, clean)
        return {"success": True, "saved_keys": list(clean)}

    def _handle_cloud(self, provider: str, action: str, body: dict[str, Any]) -> None:
        if not CLOUD_LOCK.acquire(blocking=False):
            raise ApiError("已有云端操作进行中，请稍后重试", 409)
        try:
            try:
                if action == "init":
                    run = cloud_sync.init_notion_databases if provider == "notion" else cloud_sync.init_feishu_tables
                    result = run(self.db_path)
                else:
                    run = cloud_sync.sync_notion if provider == "notion" else cloud_sync.sync_feishu
                    result = run(self.db_path, force_all=body.get("force_all") is True)
            except Exception:
                result = {"success": False}
            if action == "sync":
                _record_push_results(self.db_path, {provider: result})
        finally:
            CLOUD_LOCK.release()
        # 只返回汇总，不回显 AppToken、第三方响应、客户资料或逐行推送内容。
        payload = {k: result[k] for k in ("pushed_customers", "pushed_tasks", "pulled_completed_tasks") if type(result.get(k)) is int}
        errors = _cloud_errors(result)
        if errors:
            label = "Notion" if provider == "notion" else "飞书"
            if action == "init":
                message = f"{label} 建表失败，请检查应用凭据和目标页面的写入权限"
            else:
                message = (f"{label} 推送有 {errors} 项异常（客户成功 {payload.get('pushed_customers', 0)} 条，"
                           f"任务成功 {payload.get('pushed_tasks', 0)} 条），请检查表绑定和授权后重试")
            payload.update(success=False, error=message, error_count=errors)
            self._send_json(payload, 502)
        else:
            self._send_json({"success": True, **payload, "errors": []})


class ExclusiveHTTPServer(ThreadingHTTPServer):
    # Windows 开启 SO_REUSEADDR 会允许端口重叠绑定。
    allow_reuse_address = os.name != "nt"

    def __init__(self, server_address, handler_cls):
        host, port = server_address
        host = _loopback(host)
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), handler_cls)


def bind_first_free_port(host: str, preferred_port: int, handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int]:
    host = _loopback(host)
    if not 0 <= preferred_port <= 65535:
        raise ValueError("端口无效")
    for port in range(preferred_port, min(preferred_port + 20, 65536)):
        try:
            server = ExclusiveHTTPServer((host, port), handler_cls)
            return server, server.server_port
        except OSError:
            continue
    raise RuntimeError("端口均被占用，请使用 --port 指定其他端口")


def main() -> None:
    p = argparse.ArgumentParser(description="启动小米汽车销售本地 CRM Web 可视化面板")
    p.add_argument("--host", default="127.0.0.1", type=_loopback, help="仅限回环地址，默认 127.0.0.1")
    p.add_argument("--port", type=int, default=8799, help="监听端口（默认 8799，若被占用自动顺延）")
    p.add_argument("--db", default=None, help="SQLite 数据库路径（默认 ~/.xiaomi-crm/crm.db）")
    p.add_argument("--seed-demo-if-empty", action="store_true", help="若当前数据库尚无客户记录，自动载入演示数据方便预览")
    p.add_argument("--open", action="store_true", help="启动后自动在浏览器打开")
    p.add_argument('--demo', action='store_true', help='临时演示库，不连接微信和云服务，退出即清理')
    args = p.parse_args()
    if args.demo:
        with tempfile.TemporaryDirectory(prefix='xiaomi-crm-demo-') as root:
            args.seed_demo_if_empty = True
            serve(args, pathlib.Path(root) / 'crm.db')
    else:
        serve(args, crm_db.resolve_db_path(args.db))


def serve(args, db_path):
    CrmRequestHandler.demo_only = args.demo
    with closing(crm_db.connect_db(db_path)) as conn:
        total_cust = conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    if args.seed_demo_if_empty and total_cust == 0:
        crm_db.seed_demo_data(db_path)
    CrmRequestHandler.db_path = db_path
    server, actual_port = bind_first_free_port(args.host, args.port, CrmRequestHandler)
    url = f"http://{_authority(args.host, actual_port)}"
    print(f"🚗 小米汽车销售本地 CRM 控制台已启动: {url}", flush=True)
    print(f"📂 本地 SQLite 数据库: {db_path}", flush=True)
    if args.open:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止服务。")


if __name__ == "__main__":
    main()
