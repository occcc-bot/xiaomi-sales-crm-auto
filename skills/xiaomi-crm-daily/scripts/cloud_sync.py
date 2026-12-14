#!/usr/bin/env python3
"""Notion / 飞书增量同步。仅同步非演示客户；按授权刷新 Notion 专属客户正文块。"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
import datetime as dt
import hashlib
import json
import pathlib
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))
import crm_db  # noqa: E402

try:
    import requests as _requests  # type: ignore
except ImportError:
    _requests = None

NOTION_VERSION = "2022-06-28"
UUID32_RE = re.compile(
    r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
FEISHU_BASE_RE = re.compile(r"/base/([A-Za-z0-9]+)")

_SESSION = ContextVar('cloud_session', default=None)


def extract_notion_id(raw: str) -> str:
    raw = (raw or "").strip()
    matches = UUID32_RE.findall(raw)
    if not matches:
        return raw
    clean = matches[-1].replace("-", "").lower()
    return f"{clean[:8]}-{clean[8:12]}-{clean[12:16]}-{clean[16:20]}-{clean[20:]}"


def extract_feishu_app_token(raw: str) -> str:
    raw = (raw or "").strip()
    m = FEISHU_BASE_RE.search(raw)
    if m:
        return m.group(1)
    return raw.split("?")[0].strip("/")


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    timeout: int = 25,
    retries: int = 3,
) -> dict[str, Any]:
    req_headers = {"Content-Type": "application/json; charset=utf-8", **headers}
    # 写入超时后无法判断是否已落库，也不能拿旧的角色/版本快照再次发送。
    if method.upper() != "GET" and not url.endswith(("/query", "/tenant_access_token/internal")):
        retries = 1
    last_err: Exception | None = None

    for attempt in range(retries):
        try:
            session = _SESSION.get()
            if session is not None:
                with session.request(method=method.upper(), url=url, headers=req_headers,
                                     json=body, timeout=timeout) as resp:
                    if resp.status_code in (429, 502, 503, 504) and attempt + 1 < retries:
                        wait_s = float(resp.headers.get("Retry-After") or (1.2 * (attempt + 1)))
                        time.sleep(min(wait_s, 6.0))
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(f"HTTP {resp.status_code} ({url}): {resp.text[:500]}")
                    return resp.json() if resp.text.strip() else {}
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
                req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
                with urllib.request.urlopen(req, timeout=timeout) as uresp:
                    raw = uresp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            with closing(e):
                err_body = e.read().decode("utf-8", errors="replace")
            if e.code in (429, 502, 503, 504) and attempt + 1 < retries:
                time.sleep(1.2 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {e.code} ({url}): {err_body[:500]}") from e
        except Exception as exc:
            last_err = exc
            # HTTP 4xx 客户端校验错误直接抛出，不重复重试；网络抖动/SSL断连则自动重试
            if isinstance(exc, RuntimeError) and "HTTP 4" in str(exc) and "HTTP 429" not in str(exc):
                raise
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise RuntimeError(f"网络请求失败 ({url}): {exc}") from exc

    raise RuntimeError(f"请求失败 ({url}): {last_err}")


@contextmanager
def _cloud_db(db_path: pathlib.Path):
    """同一库的建表、回拉、推送共用跨进程互斥锁，不在 CRM 写事务中等网络。"""
    path = pathlib.Path(db_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    # 独立 SQLite 文件兼容 Windows/POSIX，连接关闭或进程退出自动释放锁。
    with closing(sqlite3.connect(str(path) + ".cloud.lock", timeout=120)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        with closing(crm_db.connect_db(path)) as conn, (_requests.Session() if _requests else nullcontext()) as session:
            token = _SESSION.set(session)
            try:
                yield conn
            finally:
                _SESSION.reset(token)


_CUSTOMER = "role = 'customer' AND is_demo = 0"
_TASK = f"is_demo = 0 AND wxid IN (SELECT wxid FROM customers WHERE {_CUSTOMER})"
_ELIGIBLE = "c.role = 'customer' AND c.is_demo = 0"
_TASK_FROM = "followup_tasks t JOIN customers c ON c.wxid = t.wxid"
_PRIVACY = ("cloud_include_raw", "cloud_include_persona", "cloud_include_wxid")


def _public_text(text: str, row: dict, cfg: dict) -> str:
    # 老数据的姓名、备注、话术也可能使用 wxid 兜底。
    wxid = row.get("wxid")
    if not wxid or cfg.get("cloud_include_wxid") == "1":
        return text
    return text.replace(wxid, row.get("customer_code") or "未编号客户")


def _export_row(row: dict, cfg: dict, notion: bool) -> dict:
    data = dict(row)
    if cfg.get("cloud_include_persona") != "1":
        for key in ("profile_notes", "persona_tags", "occupation_family", "social_relations",
                    "hobbies_interests", "moments_profile", "comm_habits", "decision_style",
                    "persona_summary", "moments_insights"):
            data.pop(key, None)
    # 判断依据可能直接引用聊天/朋友圈。
    if not notion or cfg.get("cloud_include_raw") != "1":
        data.pop("trigger_reason", None)
    if cfg.get("cloud_include_wxid") != "1":
        for key, val in data.items():
            if isinstance(val, str) and key not in (
                "customer_code", "cust_notion_page_id", "wxid", "notion_page_id", "feishu_record_id",
                "followup_date", "scheduled_test_drive_at", "last_contact_at", "next_followup_at",
            ):
                data[key] = _public_text(val, row, cfg)
        data["wxid"] = row.get("customer_code") or ""
    return data


def _current(conn, task, key):
    if task:
        sql = f"""SELECT t.*, c.revision AS owner_revision, c.customer_code,
                         c.notion_page_id AS cust_notion_page_id
                    FROM {_TASK_FROM} WHERE t.id = ? AND t.is_demo = 0 AND {_ELIGIBLE}"""
    else:
        sql = f"SELECT * FROM customers WHERE wxid = ? AND {_CUSTOMER}"
    r = conn.execute(sql, (key,)).fetchone()
    return dict(r) if r else None


def _version(row: dict, remote: str) -> tuple:
    return (row["wxid"], row["customer_code"], row["revision"], row.get("owner_revision"),
            row.get("status_dirty"), row.get("cust_notion_page_id"), row[remote])


def _privacy_changed(conn, cfg):
    settings = crm_db.get_settings(conn)
    return any(settings.get(k, "0") != cfg.get(k, "0") for k in _PRIVACY)


def _push_rows(conn, cfg, channel, force_all, send, errors, skip_tasks=()):
    """只预取主键。发送前复核资格；回执在短写事务内比较版本和授权的正文快照。"""
    notion = channel == "notion"
    remote = "notion_page_id" if notion else "feishu_record_id"
    dirty = channel + "_dirty"
    counts = [0, 0]
    for task, table, pk, eligible in ((False, "customers", "wxid", _CUSTOMER),
                                      (True, "followup_tasks", "id", _TASK)):
        # 朋友圈、语音转写等可独立变化，不一定触发 customers 的 revision/dirty。
        bodies = notion and not task and any(cfg.get(k) == "1" for k in ("cloud_include_raw", "cloud_include_persona"))
        if bodies:
            _ensure_body_table(conn)
            shared_pages = {r[0] for r in conn.execute("""SELECT notion_page_id FROM customers
                WHERE notion_page_id != '' GROUP BY notion_page_id HAVING count(*) > 1""")}
        where = "1" if force_all or bodies else f"{dirty} = 1"
        if notion and task:
            where += " OR status_dirty = 1"
        keys = conn.execute(f"SELECT {pk} FROM {table} WHERE {eligible} AND ({where}) ORDER BY {pk}").fetchall()
        for (key,) in keys:
            if task and key in skip_tasks:
                continue
            row = _current(conn, task, key)
            if not row:
                continue
            label = f"任务[{key}]" if task else f"客户[{row['customer_code'] or '未编号'}]"

            def matches(latest):
                # 建页成功后 row 只回填远端 ID，业务版本仍是最初的快照。
                return (latest and _version(latest, remote) == _version(row, remote)
                        and not _privacy_changed(conn, cfg)
                        and (not bodies or _customer_body(conn, cfg, row, data) == text))

            def check():
                if not matches(_current(conn, task, key)):
                    raise RuntimeError("发送前角色、版本、正文或隐私设置已变更")

            try:
                data = _export_row(row, cfg, notion)
                if bodies:
                    if _privacy_changed(conn, cfg):
                        raise RuntimeError("隐私设置已变更，请重新同步")
                    if row[remote] in shared_pages:
                        raise RuntimeError("多个客户关联同一 Notion 页面，无法确认归属")
                    text = _customer_body(conn, cfg, row, data)
                    if _body_changed(conn, row, text) or force_all:
                        data['_notion_body'] = text
                    elif not row[dirty]:
                        continue
                rid = send(task, data, row, check)
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    latest = _current(conn, task, key)
                    matched = matches(latest)
                    if matched:
                        clear = ", status_dirty = 0" if notion and task else ""
                        conn.execute(f"UPDATE {table} SET {remote} = ?, {dirty} = 0{clear} WHERE {pk} = ?",
                                     (rid, key))
                    elif latest or not row[remote]:
                        # 创建期间发生编辑也要记住新 ID，下一轮更新原记录而非重复创建。
                        conn.execute(f"UPDATE {table} SET {remote} = ?, {dirty} = 1 "
                                     f"WHERE {pk} = ? AND wxid = ? AND {remote} = ?",
                                     (rid, key, row["wxid"], row[remote]))
                if not matched:
                    raise RuntimeError("请求期间角色、版本或隐私设置已变更，未确认同步")
                counts[task] += 1
            except Exception as exc:
                if bodies and not row[dirty]:
                    # 包括强制同步和仅正文有变化的原本干净的页面。
                    with conn:
                        conn.execute("UPDATE customers SET notion_dirty=1 WHERE wxid=? AND customer_code=?",
                                     (key, row['customer_code']))
                errors.append(f"{label}: {exc}")
    return counts


def _run_sync(db_path, channel, sync, force_all):
    try:
        with _cloud_db(db_path) as conn:
            return sync(conn, force_all)
    except Exception as exc:
        extra = {"pulled_completed_tasks": 0} if channel == "notion" else {}
        return _result(None, channel, (0, 0), [f"{channel}: {exc}"], **extra)


def _result(conn, channel, counts, errors, **extra):
    if not errors:
        try:
            crm_db.set_settings(conn, {channel + "_last_sync_at": crm_db.now_iso()})
        except Exception as exc:
            errors.append(f"记录同步时间失败: {exc}")
    return {"success": not errors, "pushed_customers": counts[0], "pushed_tasks": counts[1],
            "errors": errors, **extra}


def _required_id(value, expected=""):
    if not isinstance(value, str) or not value.strip() or (expected and value != expected):
        raise RuntimeError("云端未返回有效或匹配的 ID")
    return value


# Notion

def _notion_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token.strip()}",
        "Notion-Version": NOTION_VERSION,
    }


def _rt(text: str) -> list[dict[str, Any]]:
    s = str(text or "").strip()
    if not s:
        return []
    return [{"type": "text", "text": {"content": s[:1900]}}]


def _sel(val: str) -> dict[str, Any] | None:
    s = str(val or "").strip().replace(",", " ")
    return {"name": s[:95]} if s else None


def _multi_sel(val: str) -> list[dict[str, str]]:
    parts = [p.strip().replace(",", " ") for p in re.split(r"[、,，;；/]+", str(val or "")) if p.strip()]
    return [{"name": p[:95]} for p in parts[:15]]


def _iso_date_or_none(val: str) -> dict[str, str] | None:
    s = str(val or "").strip()
    if len(s) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", s):
        if len(s) >= 16 and re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", s):
            return {"start": s[:10] + "T" + s[11:16] + ":00+08:00"}
        return {"start": s[:10]}
    return None


def _customer_body(conn, cfg, row, data):
    """单个段落；画像已由 _export_row 过滤，原文只在独立授权后查询。"""
    lines = []
    for field, label in (("profile_notes", "画像纪要"), ("persona_tags", "画像标签"),
                         ("occupation_family", "职业与家庭"), ("social_relations", "人际与社交圈"),
                         ("hobbies_interests", "兴趣与生活喜好"), ("moments_profile", "朋友圈画像"),
                         ("comm_habits", "作息与沟通习惯"), ("decision_style", "性格与决策风格"),
                         ("persona_summary", "相处与攻单心法"), ("moments_insights", "朋友圈线索")):
        if data.get(field):
            lines.append(f"{label}：{data[field][:1900]}")
    if cfg.get("cloud_include_raw") == "1":
        for table, fields, limit, title in (("moments", "comments_json,", 5, "🌟 近期朋友圈"),
                                             ("messages", "direction,", 12, "💬 最近微信沟通")):
            items = conn.execute(f"SELECT time_text, {fields} content FROM {table} "
                                 "WHERE wxid = ? AND is_demo = 0 ORDER BY create_time DESC, id DESC LIMIT ?",
                                 (row["wxid"], limit)).fetchall()
            if items:
                lines.append(title)
            for item in (reversed(items) if table == "messages" else items):
                prefix = ""
                if table == "messages":
                    name = "我方销售" if item["direction"] == "me" else data.get("customer_name") or "客户"
                    prefix = name[:95] + "："
                stamp = _public_text(item['time_text'], row, cfg)[:16]
                content = _public_text(item['content'], row, cfg)[:1900] or "[图片/媒体]"
                lines.append(f"[{stamp}] {prefix}{content}")
                if table == "moments":
                    inter = crm_db.parse_moment_interactions(item["comments_json"])
                    if inter["likes"]:
                        likes_txt = _public_text("、".join(inter["likes"][:12]), row, cfg)[:300]
                        lines.append(f"  ♥ 点赞：{likes_txt}")
                    for cm in inter["comments"][:6]:
                        who = _public_text(cm["author"], row, cfg)[:40]
                        msg = _public_text(cm["text"], row, cfg)[:300]
                        lines.append(f"  💬 {who}：{msg}")
    text = "\n".join(lines).replace("\r\n", "\n").replace("\r", "\n").strip()
    if cfg.get('cloud_include_wxid') != '1':
        # 引用消息里还可能出现其他联系人的微信内部 ID。
        text = re.sub(r'wxid_[a-zA-Z0-9_-]+', '[微信ID]', text, flags=re.IGNORECASE)
    return text


def _build_task_notion_blocks(t: dict[str, Any]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if t.get("suggested_script"):
        blocks.append(
            {
                "object": "block",
                "type": "callout",
                "callout": {
                    "icon": {"type": "emoji", "emoji": "💬"},
                    "color": "yellow_background",
                    "rich_text": _rt(f"推荐微信话术（可长按复制）：\n{t['suggested_script']}"),
                },
            }
        )
    if t.get("trigger_reason"):
        blocks.append(
            {
                "object": "block",
                "type": "quote",
                "quote": {"rich_text": _rt(f"判断依据：{t['trigger_reason']}")},
            }
        )
    return blocks


def _ensure_body_table(conn):
    # 不缓存正文。追加前先落随机标记；回执丢失时只恢复这一次写入，绝不按标题认领旧块。
    conn.execute("""CREATE TABLE IF NOT EXISTS notion_customer_blocks (
        page_id TEXT PRIMARY KEY, customer_code TEXT NOT NULL, block_id TEXT UNIQUE,
        marker TEXT NOT NULL UNIQUE, content_hash TEXT NOT NULL DEFAULT '', pending_hash TEXT NOT NULL DEFAULT ''
    )""")


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _body_state(conn, row):
    state = conn.execute('SELECT * FROM notion_customer_blocks WHERE page_id=?', (row['notion_page_id'],)).fetchone()
    if state and state['customer_code'] != row['customer_code']:
        raise RuntimeError('Notion 正文所属客户不匹配')
    return state


def _body_changed(conn, row, text):
    state = _body_state(conn, row)
    if not state:
        return bool(text)
    if not state['block_id'] and not state['pending_hash']:
        raise RuntimeError('Notion 正文登记不完整，无法确认归属')
    return bool(state['pending_hash']) or state['content_hash'] != _digest(text)


def _block_text(block):
    return ''.join(part.get('text', {}).get('content', '') for part in block.get('paragraph', {}).get('rich_text', []))


def _verify_block(block, page_id, block_id, marker, bot):
    bid = _required_id(block.get('id'), block_id)
    parent = block.get('parent', {})
    text = _block_text(block)
    if (bid == page_id or parent.get('type') != 'page_id' or parent.get('page_id') != page_id
            or block.get('archived') or block.get('in_trash') or block.get('type') != 'paragraph'
            or block.get('created_by', {}).get('id') != bot or block.get('last_edited_by', {}).get('id') != bot
            or text.partition('\n')[0] != marker):
        raise RuntimeError('Notion 正文块已移动、被手工修改或无法确认归属，未覆盖')
    return bid, _digest(text.partition('\n')[2])


def _recover_append(headers, url, marker):
    """只有上次追加结果不明才分页查找；无完整结果或标记冲突时禁止再次追加。"""
    match = None
    seen = set()
    params = {'page_size': 100}
    while True:
        res = _http_json('GET', url + '?' + urllib.parse.urlencode(params), headers)
        if not isinstance(res.get('results'), list) or not isinstance(res.get('has_more'), bool):
            raise RuntimeError('Notion 正文分页信息无效')
        for block in res['results']:
            if marker in _block_text(block):
                if match is not None:
                    raise RuntimeError('Notion 正文标记重复，无法确认归属')
                match = block
        if not res['has_more']:
            return match
        cursor = _required_id(res.get('next_cursor'))
        if cursor in seen:
            raise RuntimeError('Notion 正文分页游标重复')
        seen.add(cursor)
        params['start_cursor'] = cursor


def _sync_customer_body(conn, headers, row, text, page, db_id, check):
    page_id = row['notion_page_id']
    state = _body_state(conn, row)
    if not state and not text:
        return
    parent = page.get('parent', {})
    if (parent.get('type') != 'database_id' or parent.get('database_id') != db_id
            or page.get('archived') or page.get('in_trash')):
        raise RuntimeError('Notion 客户页面不属于当前资料库')
    bot = _required_id(page.get('last_edited_by', {}).get('id'))
    base = 'https://api.notion.com/v1/blocks/'
    children_url = base + page_id + '/children'
    desired = _digest(text)
    block_id = None
    if state:
        marker, block_id = state['marker'], state['block_id']
        remote = (_http_json('GET', base + block_id, headers) if block_id else
                  _recover_append(headers, children_url, marker))
        if remote is not None:
            block_id, actual = _verify_block(remote, page_id, block_id, marker, bot)
            if actual not in (state['content_hash'], state['pending_hash']):
                raise RuntimeError('Notion 正文已被改写，未覆盖')
            # 上次 PATCH 超时也可能已生效，先确认实际版本，再决定是否需要新写入。
            if state['pending_hash']:
                with conn:
                    conn.execute("""UPDATE notion_customer_blocks SET block_id=?,content_hash=?,pending_hash=''
                                    WHERE page_id=?""", (block_id, actual, page_id))
            if actual == desired:
                return
        elif block_id:
            raise RuntimeError('无法核实已登记的 Notion 正文块')
    else:
        marker = '🔄 CRM 自动更新 · ' + secrets.token_hex(8)

    content = marker + ('\n' + text if text else '')
    # 即使全是双 UTF-16 单元字符也不超过每段 2000；各字段分别限长，不挤掉最新消息。
    rich = [{'type': 'text', 'text': {'content': content[i:i+950]}} for i in range(0, len(content), 950)]
    payload = {'paragraph': {'rich_text': rich}}
    with conn:
        if not state:
            conn.execute('INSERT INTO notion_customer_blocks(page_id,customer_code,marker) VALUES(?,?,?)',
                         (page_id, row['customer_code'], marker))
        conn.execute('UPDATE notion_customer_blocks SET pending_hash=? WHERE page_id=?', (desired, page_id))
    check()
    if block_id:
        result = _http_json('PATCH', base + block_id, headers, payload)
    else:
        res = _http_json('PATCH', children_url, headers, {
            'children': [{'object': 'block', 'type': 'paragraph', **payload}]})
        if not isinstance(res.get('results'), list) or len(res['results']) != 1:
            raise RuntimeError('Notion 未确认追加唯一正文块')
        result = res['results'][0]
    bid, actual = _verify_block(result, page_id, block_id, marker, bot)
    if actual != desired:
        raise RuntimeError('Notion 正文回执内容不匹配')
    with conn:
        conn.execute("UPDATE notion_customer_blocks SET block_id=?,content_hash=?,pending_hash='' WHERE page_id=?",
                     (bid, actual, page_id))


def init_notion_databases(db_path: pathlib.Path) -> dict[str, Any]:
    with _cloud_db(db_path) as conn:
        return _init_notion(conn)


def _init_notion(conn):
    cfg = crm_db.get_settings(conn)
    token = cfg.get("notion_token", "").strip()
    parent_raw = cfg.get("notion_parent_page_id", "").strip()
    if not token or not parent_raw:
        raise ValueError("请先在设置中填写 Notion Integration Token 与父页面 URL/ID")

    parent_id = extract_notion_id(parent_raw)
    headers = _notion_headers(token)

    cust_schema = {
        "parent": {"type": "page_id", "page_id": parent_id},
        "title": [{"type": "text", "text": {"content": "🚗 小米汽车·客户资料库"}}],
        "properties": {
            "客户姓名": {"title": {}},
            "微信备注": {"rich_text": {}},
            "意向车型": {"select": {"options": [
                {"name": "SU7", "color": "blue"},
                {"name": "SU7 Pro", "color": "purple"},
                {"name": "SU7 Max", "color": "orange"},
                {"name": "SU7 Ultra", "color": "yellow"},
                {"name": "YU7", "color": "green"},
                {"name": "YU7 Pro", "color": "pink"},
                {"name": "YU7 Max", "color": "red"},
                {"name": "待确认", "color": "gray"},
            ]}},
            "意向颜色": {"select": {}},
            "预算范围": {"rich_text": {}},
            "购车时间": {"select": {"options": [
                {"name": "一周内", "color": "red"},
                {"name": "一个月内", "color": "orange"},
                {"name": "三个月内", "color": "yellow"},
                {"name": "半年以上", "color": "gray"},
                {"name": "观望中", "color": "default"},
            ]}},
            "购车用途": {"rich_text": {}},
            "当前车辆": {"rich_text": {}},
            "是否置换": {"select": {"options": [
                {"name": "是", "color": "green"},
                {"name": "否", "color": "gray"},
                {"name": "待确认", "color": "yellow"},
            ]}},
            "是否需要贷款": {"select": {"options": [
                {"name": "是", "color": "blue"},
                {"name": "否", "color": "gray"},
                {"name": "待确认", "color": "yellow"},
            ]}},
            "关注竞品": {"multi_select": {}},
            "核心关注点": {"multi_select": {}},
            "主要顾虑": {"rich_text": {}},
            "决策人": {"rich_text": {}},
            "是否试驾": {"select": {"options": [
                {"name": "未试驾", "color": "gray"},
                {"name": "已预约试驾", "color": "blue"},
                {"name": "已试驾", "color": "green"},
                {"name": "二次试驾", "color": "orange"},
            ]}},
            "预约试驾日期": {"date": {}},
            "销售阶段": {"select": {"options": [
                {"name": "初步接触", "color": "default"},
                {"name": "需求沟通", "color": "blue"},
                {"name": "邀约试驾", "color": "purple"},
                {"name": "深度考虑", "color": "yellow"},
                {"name": "议价促单", "color": "orange"},
                {"name": "已锁单", "color": "green"},
                {"name": "已交付", "color": "green"},
                {"name": "暂缓或战败", "color": "gray"},
            ]}},
            "意向等级": {"select": {"options": [
                {"name": "S", "color": "red"},
                {"name": "A", "color": "orange"},
                {"name": "B", "color": "yellow"},
                {"name": "C", "color": "blue"},
                {"name": "D", "color": "gray"},
            ]}},
            "最后联系": {"date": {}},
            "回复状态": {"select": {"options": [
                {"name": "我方待回", "color": "red"},
                {"name": "等待客户回复", "color": "yellow"},
                {"name": "已收尾", "color": "gray"},
            ]}},
            "下次跟进": {"date": {}},
            "跟进时间说明": {"rich_text": {}},
            "AI 建议": {"rich_text": {}},
            "AI 置信度": {"select": {"options": [
                {"name": "高", "color": "green"},
                {"name": "中", "color": "yellow"},
                {"name": "低", "color": "gray"},
            ]}},
            "画像纪要": {"rich_text": {}},
            "画像标签": {"multi_select": {}},
            "人际与社交圈": {"rich_text": {}},
            "兴趣与喜好": {"rich_text": {}},
            "朋友圈画像": {"rich_text": {}},
            "沟通习惯与偏好": {"rich_text": {}},
            "朋友圈线索": {"rich_text": {}},
            "wxid": {"rich_text": {}},
        },
    }
    cust_res = _http_json("POST", "https://api.notion.com/v1/databases", headers, cust_schema)
    cust_db_id = _required_id(cust_res.get("id"))

    task_schema = {
        "parent": {"type": "page_id", "page_id": parent_id},
        "title": [{"type": "text", "text": {"content": "📋 小米汽车·每日跟进任务库"}}],
        "properties": {
            "建议行动": {"title": {}},
            "客户": {"rich_text": {}},
            "关联客户档案": {
                "relation": {
                    "database_id": cust_db_id,
                    "single_property": {},
                }
            },
            "优先级": {"select": {"options": [
                {"name": "🔴 高", "color": "red"},
                {"name": "🟡 中", "color": "yellow"},
                {"name": "🟢 低", "color": "green"},
            ]}},
            "跟进日期": {"date": {}},
            "跟进时间": {"rich_text": {}},
            "状态": {"select": {"options": [
                {"name": "待处理", "color": "orange"},
                {"name": "已完成", "color": "green"},
                {"name": "暂缓", "color": "gray"},
                {"name": "已取消", "color": "red"},
            ]}},
            "参考话术": {"rich_text": {}},
            "判断依据": {"rich_text": {}},
            "本地任务ID": {"number": {}},
        },
    }
    task_res = _http_json("POST", "https://api.notion.com/v1/databases", headers, task_schema)
    task_db_id = _required_id(task_res.get("id"))

    with conn:
        conn.execute(f"UPDATE customers SET notion_page_id = '', notion_dirty = 1 WHERE {_CUSTOMER}")
        conn.execute(f"UPDATE followup_tasks SET notion_page_id = '', notion_dirty = 1 WHERE {_TASK}")
        crm_db.set_settings(conn, {
            "notion_parent_page_id": parent_id,
            "notion_customers_db_id": cust_db_id,
            "notion_tasks_db_id": task_db_id,
            "notion_customers_url": cust_res.get("url", ""),
            "notion_tasks_url": task_res.get("url", ""),
        })
    return {
        "success": True,
        "customers_db_id": cust_db_id,
        "tasks_db_id": task_db_id,
        "customers_url": cust_res.get("url", ""),
        "tasks_url": task_res.get("url", ""),
    }


def _customer_to_notion_props(c: dict[str, Any]) -> dict[str, Any]:
    props: dict[str, Any] = {
        "客户姓名": {"title": _rt(c.get("customer_name") or c.get("wx_remark") or c.get("wxid") or "未命名客户")},
        "微信备注": {"rich_text": _rt(c.get("wx_remark", ""))},
        "预算范围": {"rich_text": _rt(c.get("budget_range", ""))},
        "购车用途": {"rich_text": _rt(c.get("purchase_purpose", ""))},
        "当前车辆": {"rich_text": _rt(c.get("current_car", ""))},
        "关注竞品": {"multi_select": _multi_sel(c.get("competitors", ""))},
        "核心关注点": {"multi_select": _multi_sel(c.get("core_focus", ""))},
        "主要顾虑": {"rich_text": _rt(c.get("main_concerns", ""))},
        "决策人": {"rich_text": _rt(c.get("decision_makers", ""))},
        "预约试驾日期": {"date": _iso_date_or_none(c.get("scheduled_test_drive_at", ""))},
        "最后联系": {"date": _iso_date_or_none(c.get("last_contact_at", ""))},
        "下次跟进": {"date": _iso_date_or_none(c.get("next_followup_at", ""))},
        "跟进时间说明": {"rich_text": _rt(c.get("next_followup_label", ""))},
        "AI 建议": {"rich_text": _rt(c.get("ai_suggestion", ""))},
        "wxid": {"rich_text": _rt(c.get("wxid", ""))},
    }
    if "profile_notes" in c:
        props.update({
            "画像纪要": {"rich_text": _rt(c["profile_notes"])},
            "画像标签": {"multi_select": _multi_sel(c.get("persona_tags", ""))},
            "人际与社交圈": {"rich_text": _rt(c.get("social_relations", ""))},
            "兴趣与喜好": {"rich_text": _rt(c.get("hobbies_interests", ""))},
            "朋友圈画像": {"rich_text": _rt(c.get("moments_profile", ""))},
            "沟通习惯与偏好": {"rich_text": _rt(c.get("comm_habits", ""))},
            "朋友圈线索": {"rich_text": _rt(c.get("moments_insights", ""))},
        })
    for col, key in [
        ("意向车型", "intent_model"),
        ("意向颜色", "intent_color"),
        ("购车时间", "purchase_timeline"),
        ("是否置换", "is_trade_in"),
        ("是否需要贷款", "needs_loan"),
        ("是否试驾", "test_drive_status"),
        ("销售阶段", "sales_stage"),
        ("意向等级", "intent_level"),
        ("回复状态", "awaiting_reply_status"),
        ("AI 置信度", "ai_confidence"),
    ]:
        sel = _sel(c.get(key, ""))
        if sel:
            props[col] = {"select": sel}
        elif c.get("notion_page_id"):
            props[col] = {"select": None}
    return props


def _task_to_notion_props(t: dict[str, Any], cust_notion_page_id: str) -> dict[str, Any]:
    props: dict[str, Any] = {
        "建议行动": {"title": _rt(t.get("suggested_action", "跟进客户"))},
        "客户": {"rich_text": _rt(t.get("customer_name") or t.get("wxid"))},
        "优先级": {"select": _sel(t.get("priority", "🟡 中"))},
        "跟进日期": {"date": _iso_date_or_none(t.get("followup_date", ""))},
        "跟进时间": {"rich_text": _rt(t.get("followup_time_label", ""))},
        "状态": {"select": _sel(t.get("status", "待处理"))},
        "参考话术": {"rich_text": _rt(t.get("suggested_script", ""))},
        "本地任务ID": {"number": int(t["id"])},
    }
    if "trigger_reason" in t:
        props["判断依据"] = {"rich_text": _rt(t["trigger_reason"])}
    if cust_notion_page_id:
        props["关联客户档案"] = {"relation": [{"id": cust_notion_page_id}]}
    return props


def _pull_completed(conn, headers, db_id, errors):
    # 在第一页请求之前取版本；完整读取后才落库，避免中途失败后反向覆盖未读页。
    snapshots = {}
    for row in conn.execute(f"""SELECT t.id, t.wxid, t.notion_page_id, t.notion_dirty, t.revision,
                                       t.status, t.status_dirty, c.revision AS owner_revision
                                 FROM {_TASK_FROM} WHERE {_ELIGIBLE} AND t.is_demo = 0
                                  AND t.notion_page_id != ''"""):
        pid = row["notion_page_id"]
        if pid in snapshots:
            raise ValueError("多个本地任务关联同一 Notion 页面")
        snapshots[pid] = row

    body = {"filter": {"property": "状态", "select": {"equals": "已完成"}}, "page_size": 100}
    seen, completed = set(), set()
    while True:
        res = _http_json("POST", f"https://api.notion.com/v1/databases/{db_id}/query", headers, body)
        if not isinstance(res.get("results"), list) or not isinstance(res.get("has_more"), bool):
            raise RuntimeError("Notion 查询响应缺少有效分页信息")
        for page in res["results"]:
            pid = _required_id(page.get("id"))
            if pid in snapshots:
                local = snapshots[pid]
                local_id = page.get("properties", {}).get("本地任务ID", {}).get("number")
                if local_id is not None and local_id != local["id"]:
                    raise RuntimeError(f"任务[{local['id']}]: Notion 页面与本地任务编号冲突")
                if local["status"] in ("待处理", "暂缓") and not local["status_dirty"]:
                    completed.add(pid)
        if not res["has_more"]:
            break
        cursor = _required_id(res.get("next_cursor"))
        if cursor in seen:
            raise RuntimeError("Notion 分页游标重复")
        seen.add(cursor)
        body = {**body, "start_cursor": cursor}

    conflicts, affected = set(), set()
    with conn:
        for pid in completed:
            r = snapshots[pid]
            cur = conn.execute(
                f"""UPDATE followup_tasks SET status = '已完成', feishu_dirty = 1, updated_at = ?
                     WHERE id = ? AND revision = ? AND notion_page_id = ? AND is_demo = 0
                       AND status IN ('待处理', '暂缓') AND status_dirty = 0 AND notion_dirty = ? AND wxid = ?
                       AND EXISTS (SELECT 1 FROM customers c WHERE c.wxid = followup_tasks.wxid
                                   AND {_ELIGIBLE} AND c.revision = ?)""",
                (crm_db.now_iso(), r["id"], r["revision"], pid, r["notion_dirty"], r["wxid"], r["owner_revision"]),
            )
            if not cur.rowcount:
                conflicts.add(r["id"])
                errors.append(f"任务[{r['id']}]: 回拉期间角色或版本已变化，推迟同步")
                continue
            # 状态更新触发双端 dirty；只撤掉本次回拉产生的 Notion 回声，不丢本地内容修改。
            if not r["notion_dirty"]:
                conn.execute("UPDATE followup_tasks SET notion_dirty = 0 WHERE id = ?", (r["id"],))
            affected.add(r["wxid"])
        # 所有任务比较完版本再刷新，避免同一客户的下一条任务发生伪冲突。
        for wxid in affected:
            crm_db.refresh_next_followup(conn, wxid)
    return len(completed) - len(conflicts), conflicts


def sync_notion(db_path: pathlib.Path, force_all: bool = False) -> dict[str, Any]:
    return _run_sync(db_path, "notion", _sync_notion, force_all)


def _sync_notion(conn, force_all):
    cfg = crm_db.get_settings(conn)
    token = cfg.get("notion_token", "").strip()
    cust_db_id = extract_notion_id(cfg.get("notion_customers_db_id", ""))
    task_db_id = extract_notion_id(cfg.get("notion_tasks_db_id", ""))
    if not token or not cust_db_id or not task_db_id:
        raise ValueError("Notion 尚未完成建表绑定，请先点击「一键自动建表」或填入两个 Database ID")

    headers = _notion_headers(token)

    errors = []
    try:
        if cfg.get("cloud_include_persona") == "1":
            # 仅显式授权时兼容旧版资料库。
            res = _http_json("PATCH", f"https://api.notion.com/v1/databases/{cust_db_id}", headers, {
                "properties": {"画像纪要": {"rich_text": {}}, "画像标签": {"multi_select": {}},
                               "人际与社交圈": {"rich_text": {}}, "兴趣与喜好": {"rich_text": {}},
                               "朋友圈画像": {"rich_text": {}}, "沟通习惯与偏好": {"rich_text": {}},
                               "朋友圈线索": {"rich_text": {}}},
            })
            _required_id(res.get("id"), cust_db_id)
        pulled, conflicts = _pull_completed(conn, headers, task_db_id, errors)
    except Exception as exc:
        return _result(conn, "notion", (0, 0), [f"Notion 建列/回拉失败: {exc}"], pulled_completed_tasks=0)

    def send(task, data, row, check):
        page_id = row["notion_page_id"]
        if task and not page_id and not row["cust_notion_page_id"]:
            raise RuntimeError("客户档案尚未建页，保留任务待重试")
        props = (_task_to_notion_props(data, row["cust_notion_page_id"]) if task
                 else _customer_to_notion_props(data))
        # 普通内容更新不应反向撤销刚在手机上勾选的完成状态。
        if task and page_id and not row["status_dirty"] and row["status"] in ("待处理", "暂缓"):
            props.pop("状态")
        body = {"properties": props}
        url = "https://api.notion.com/v1/pages"
        if page_id:
            url += f"/{page_id}"
        else:
            body["parent"] = {"database_id": task_db_id if task else cust_db_id}
            if task:
                blocks = _build_task_notion_blocks(data)
                if blocks:
                    body["children"] = blocks
        check()
        res = _http_json("PATCH" if page_id else "POST", url, headers, body)
        rid = _required_id(res.get("id"), page_id)
        if not task and '_notion_body' in data:
            if not page_id:
                # 建页与追加是两次独立请求。先保存 ID，正文失败或中途改角色也不能重复建页。
                with conn:
                    cur = conn.execute("""UPDATE customers SET notion_page_id=?, notion_dirty=1
                                          WHERE wxid=? AND customer_code=? AND notion_page_id=''""",
                                       (rid, row['wxid'], row['customer_code']))
                    if not cur.rowcount:
                        raise RuntimeError('建页期间客户或页面绑定已变更')
                row['notion_page_id'] = rid
            check()
            _sync_customer_body(conn, headers, row, data['_notion_body'], res, cust_db_id, check)
        return rid

    counts = _push_rows(conn, cfg, "notion", force_all, send, errors, conflicts)
    return _result(conn, "notion", counts, errors, pulled_completed_tasks=pulled)


# ==============================================================================
# 2. 飞书多维表格 (Feishu Bitable) 自动建表与增量同步
# ==============================================================================

def _feishu_tenant_token(app_id: str, app_secret: str) -> str:
    res = _http_json(
        "POST",
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        {},
        {"app_id": app_id.strip(), "app_secret": app_secret.strip()},
    )
    if res.get("code") != 0:
        raise RuntimeError(f"飞书鉴权失败: {res.get('msg')} (code={res.get('code')})")
    return _required_id(res.get("tenant_access_token"))


def _feishu_headers(tenant_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tenant_token}"}


def _date_to_ms(val: str) -> int | None:
    s = str(val or "").strip()
    if not s:
        return None
    try:
        value = dt.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return int(value.timestamp() * 1000)


def _feishu_date(value, column):
    ms = _date_to_ms(value)
    if ms is None and str(value or "").strip():
        raise ValueError(f"{column}格式无效")
    return ms


def init_feishu_tables(db_path: pathlib.Path) -> dict[str, Any]:
    with _cloud_db(db_path) as conn:
        return _init_feishu(conn)


def _init_feishu(conn):
    cfg = crm_db.get_settings(conn)
    app_id = cfg.get("feishu_app_id", "").strip()
    app_secret = cfg.get("feishu_app_secret", "").strip()
    if not app_id or not app_secret:
        raise ValueError("请先在设置中填写飞书自建应用的 App ID 与 App Secret")

    token = _feishu_tenant_token(app_id, app_secret)
    headers = _feishu_headers(token)

    app_token = extract_feishu_app_token(cfg.get("feishu_app_token", ""))
    app_url = cfg.get("feishu_app_url", "")
    if not app_token:
        app_res = _http_json(
            "POST",
            "https://open.feishu.cn/open-apis/bitable/v1/apps",
            headers,
            {"name": "小米汽车·客户与跟进作战中心"},
        )
        if app_res.get("code") != 0:
            raise RuntimeError(f"创建飞书多维表格失败: {app_res}")
        app_token = _required_id(app_res["data"]["app"]["app_token"])
        app_url = app_res["data"]["app"].get("url", "")

    cust_table_body = {
        "table": {
            "name": "客户资料库",
            "default_view_name": "全部客户",
            "fields": [
                {"field_name": "客户姓名", "type": 1},
                {"field_name": "微信备注", "type": 1},
                {"field_name": "意向车型", "type": 3},
                {"field_name": "意向颜色", "type": 3},
                {"field_name": "预算范围", "type": 1},
                {"field_name": "购车时间", "type": 3},
                {"field_name": "购车用途", "type": 1},
                {"field_name": "当前车辆", "type": 1},
                {"field_name": "是否置换", "type": 3},
                {"field_name": "是否需要贷款", "type": 3},
                {"field_name": "关注竞品", "type": 4},
                {"field_name": "核心关注点", "type": 4},
                {"field_name": "主要顾虑", "type": 1},
                {"field_name": "决策人", "type": 1},
                {"field_name": "是否试驾", "type": 3},
                {"field_name": "预约试驾日期", "type": 5},
                {"field_name": "销售阶段", "type": 3},
                {"field_name": "意向等级", "type": 3},
                {"field_name": "最后联系", "type": 5},
                {"field_name": "回复状态", "type": 3},
                {"field_name": "下次跟进", "type": 5},
                {"field_name": "AI 建议", "type": 1},
                {"field_name": "AI 置信度", "type": 3},
                {"field_name": "画像纪要", "type": 1},
                {"field_name": "画像标签", "type": 4},
                {"field_name": "人际与社交圈", "type": 1},
                {"field_name": "兴趣与喜好", "type": 1},
                {"field_name": "朋友圈画像", "type": 1},
                {"field_name": "沟通习惯与偏好", "type": 1},
                {"field_name": "朋友圈线索", "type": 1},
                {"field_name": "wxid", "type": 1},
            ],
        }
    }
    c_res = _http_json(
        "POST",
        f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables",
        headers,
        cust_table_body,
    )
    if c_res.get("code") != 0:
        raise RuntimeError(f"创建飞书客户资料库失败: {c_res}")
    cust_table_id = _required_id(c_res["data"]["table_id"])

    task_table_body = {
        "table": {
            "name": "跟进任务库",
            "default_view_name": "待办跟进",
            "fields": [
                {"field_name": "客户", "type": 1},
                {"field_name": "优先级", "type": 3},
                {"field_name": "建议行动", "type": 1},
                {"field_name": "跟进日期", "type": 5},
                {"field_name": "跟进时间", "type": 1},
                {"field_name": "状态", "type": 3, "property": {"options": [
                    {"name": name} for name in ("待处理", "已完成", "暂缓", "已取消")
                ]}},
                {"field_name": "参考话术", "type": 1},
                {"field_name": "判断依据", "type": 1},
                {"field_name": "本地任务ID", "type": 2},
            ],
        }
    }
    t_res = _http_json(
        "POST",
        f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables",
        headers,
        task_table_body,
    )
    if t_res.get("code") != 0:
        raise RuntimeError(f"创建飞书跟进任务库失败: {t_res}")
    task_table_id = _required_id(t_res["data"]["table_id"])

    with conn:
        conn.execute(f"UPDATE customers SET feishu_record_id = '', feishu_dirty = 1 WHERE {_CUSTOMER}")
        conn.execute(f"UPDATE followup_tasks SET feishu_record_id = '', feishu_dirty = 1 WHERE {_TASK}")
        crm_db.set_settings(conn, {
            "feishu_app_token": app_token,
            "feishu_app_url": app_url,
            "feishu_customers_table_id": cust_table_id,
            "feishu_tasks_table_id": task_table_id,
        })
    return {
        "success": True,
        "app_token": app_token,
        "app_url": app_url,
        "customers_table_id": cust_table_id,
        "tasks_table_id": task_table_id,
    }


def _customer_to_feishu_fields(c: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "客户姓名": c.get("customer_name") or c.get("wx_remark") or c.get("wxid") or "未命名客户",
        "微信备注": c.get("wx_remark", ""),
        "预算范围": c.get("budget_range", ""),
        "购车用途": c.get("purchase_purpose", ""),
        "当前车辆": c.get("current_car", ""),
        "主要顾虑": c.get("main_concerns", ""),
        "决策人": c.get("decision_makers", ""),
        "AI 建议": c.get("ai_suggestion", ""),
        "wxid": c.get("wxid", ""),
    }
    if "profile_notes" in c:
        fields.update({
            "画像纪要": c["profile_notes"],
            "人际与社交圈": c.get("social_relations", ""),
            "兴趣与喜好": c.get("hobbies_interests", ""),
            "朋友圈画像": c.get("moments_profile", ""),
            "沟通习惯与偏好": c.get("comm_habits", ""),
            "朋友圈线索": c.get("moments_insights", ""),
        })
    for col, key in [
        ("意向车型", "intent_model"),
        ("意向颜色", "intent_color"),
        ("购车时间", "purchase_timeline"),
        ("是否置换", "is_trade_in"),
        ("是否需要贷款", "needs_loan"),
        ("是否试驾", "test_drive_status"),
        ("销售阶段", "sales_stage"),
        ("意向等级", "intent_level"),
        ("回复状态", "awaiting_reply_status"),
        ("AI 置信度", "ai_confidence"),
    ]:
        val = str(c.get(key) or "").strip()
        if val:
            fields[col] = val
        elif c.get("feishu_record_id"):
            fields[col] = None

    for col, key in [("关注竞品", "competitors"), ("核心关注点", "core_focus"), ("画像标签", "persona_tags")]:
        if col == "画像标签" and "profile_notes" not in c:
            continue
        items = [p.strip() for p in re.split(r"[、,，;；/]+", str(c.get(key) or "")) if p.strip()]
        if items:
            fields[col] = items
        elif c.get("feishu_record_id"):
            fields[col] = []

    for col, key in [
        ("预约试驾日期", "scheduled_test_drive_at"),
        ("最后联系", "last_contact_at"),
        ("下次跟进", "next_followup_at"),
    ]:
        ms = _feishu_date(c.get(key, ""), col)
        if ms is not None or c.get("feishu_record_id"):
            fields[col] = ms
    return fields


def sync_feishu(db_path: pathlib.Path, force_all: bool = False) -> dict[str, Any]:
    return _run_sync(db_path, "feishu", _sync_feishu, force_all)


def _sync_feishu(conn, force_all):
    cfg = crm_db.get_settings(conn)
    app_id = cfg.get("feishu_app_id", "").strip()
    app_secret = cfg.get("feishu_app_secret", "").strip()
    app_token = extract_feishu_app_token(cfg.get("feishu_app_token", ""))
    cust_tid = cfg.get("feishu_customers_table_id", "").strip()
    task_tid = cfg.get("feishu_tasks_table_id", "").strip()

    if not (app_id and app_secret and app_token and cust_tid and task_tid):
        raise ValueError("飞书多维表格尚未完成建表绑定，请先点击「一键自动建表」")

    headers = _feishu_headers(_feishu_tenant_token(app_id, app_secret))
    errors = []
    healed_persona_cols = False

    def send(task, data, row, check):
        nonlocal healed_persona_cols
        if task:
            fields = {
                "客户": data["customer_name"] or data["wxid"], "优先级": data["priority"],
                "建议行动": data["suggested_action"], "跟进时间": data["followup_time_label"],
                "状态": data["status"], "参考话术": data["suggested_script"], "本地任务ID": data["id"],
            }
            fields["跟进日期"] = _feishu_date(data["followup_date"], "跟进日期")
        else:
            fields = _customer_to_feishu_fields(data)
        rec_id = row["feishu_record_id"]
        tid = task_tid if task else cust_tid
        url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{tid}/records"
        if rec_id:
            url += f"/{rec_id}"
        check()
        res = _http_json("PUT" if rec_id else "POST", url, headers, {"fields": fields})
        if not task and res.get("code") == 1254045 and "profile_notes" in data and not healed_persona_cols:
            healed_persona_cols = True
            fields_url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{app_token}/tables/{tid}/fields"
            for col_name, col_type in (
                ("画像纪要", 1), ("画像标签", 4), ("人际与社交圈", 1), ("兴趣与喜好", 1),
                ("朋友圈画像", 1), ("沟通习惯与偏好", 1), ("朋友圈线索", 1),
            ):
                _http_json("POST", fields_url, headers, {"field_name": col_name, "type": col_type})
            check()
            res = _http_json("PUT" if rec_id else "POST", url, headers, {"fields": fields})
        if res.get("code") != 0:
            raise RuntimeError(f"飞书写入失败: {res.get('msg')} (code={res.get('code')})")
        return _required_id(res["data"]["record"].get("record_id"), rec_id)

    counts = _push_rows(conn, cfg, "feishu", force_all, send, errors)
    return _result(conn, "feishu", counts, errors)


def main() -> None:
    p = argparse.ArgumentParser(description="Notion / 飞书多维表格一键建表与增量推送工具")
    p.add_argument("--db", default=None)
    p.add_argument("--force-all", action="store_true", help="强制刷新受管属性及已授权的 Notion 专属客户正文")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("notion-init")
    sub.add_parser("notion-sync")
    sub.add_parser("feishu-init")
    sub.add_parser("feishu-sync")
    args = p.parse_args()
    db_path = crm_db.resolve_db_path(args.db)

    if args.action == "notion-init":
        out = init_notion_databases(db_path)
    elif args.action == "notion-sync":
        out = sync_notion(db_path, force_all=args.force_all)
    elif args.action == "feishu-init":
        out = init_feishu_tables(db_path)
    else:
        out = sync_feishu(db_path, force_all=args.force_all)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not out["success"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
