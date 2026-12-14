"""SQLite 业务规则。所有写操作使用调用方事务；不联网，不调用模型。"""
from __future__ import annotations

import datetime as dt
import csv
from contextlib import closing
import json
import sqlite3
import uuid


def now():
    return dt.datetime.now().isoformat(sep=' ', timespec='seconds')


def date_text(value):
    return dt.datetime.strptime(str(value), '%Y-%m-%d').date().isoformat()


EXTRA_COLUMNS = {
    'customers': {
        'customer_code': "TEXT NOT NULL DEFAULT ''", 'locked_fields': "TEXT NOT NULL DEFAULT '[]'",
        'revision': 'INTEGER NOT NULL DEFAULT 1', 'advice_confidence': "TEXT NOT NULL DEFAULT ''",
    },
    'followup_tasks': {
        'revision': 'INTEGER NOT NULL DEFAULT 1', 'source': "TEXT NOT NULL DEFAULT 'manual'",
        'task_key': "TEXT NOT NULL DEFAULT ''", 'task_type': "TEXT NOT NULL DEFAULT ''",
        'is_locked': 'INTEGER NOT NULL DEFAULT 0', 'status_dirty': 'INTEGER NOT NULL DEFAULT 0',
        'advice_confidence': "TEXT NOT NULL DEFAULT ''",
    },
}

EXTRA_SQL = """
CREATE UNIQUE INDEX IF NOT EXISTS unique_customer_code ON customers(customer_code) WHERE customer_code != '';
CREATE TRIGGER IF NOT EXISTS create_customer_code AFTER INSERT ON customers WHEN NEW.customer_code=''
BEGIN
  UPDATE customers SET customer_code='XM-' || upper(hex(randomblob(6))) WHERE wxid=NEW.wxid;
END;
CREATE UNIQUE INDEX IF NOT EXISTS unique_task_key ON followup_tasks(wxid,source,task_key) WHERE task_key != '';
CREATE TABLE IF NOT EXISTS commitments (
    id INTEGER PRIMARY KEY, wxid TEXT NOT NULL REFERENCES customers(wxid) ON DELETE CASCADE,
    owner TEXT NOT NULL CHECK(owner IN ('sales','customer')), content TEXT NOT NULL,
    due_at TEXT NOT NULL, message_id INTEGER NOT NULL, evidence TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '待履行', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(wxid,owner,message_id,content)
);
CREATE TRIGGER IF NOT EXISTS task_commitment_state AFTER UPDATE OF status, followup_date ON followup_tasks
WHEN NEW.source='rule' AND NEW.task_key LIKE 'commitment:%'
BEGIN
  UPDATE commitments SET status=CASE NEW.status WHEN '已完成' THEN '已履行' WHEN '已取消' THEN '已取消' ELSE '待履行' END,
    due_at=CASE WHEN OLD.followup_date!=NEW.followup_date THEN NEW.followup_date || substr(due_at,11) ELSE due_at END,
    updated_at=NEW.updated_at WHERE wxid=NEW.wxid AND 'commitment:'||id=NEW.task_key;
END;
CREATE TABLE IF NOT EXISTS workflow_runs (
    run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', snapshot TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS single_active_run ON workflow_runs(status) WHERE status='running';
CREATE TABLE IF NOT EXISTS archive_batches (
    batch_id TEXT PRIMARY KEY, wxid TEXT NOT NULL, revision INTEGER NOT NULL,
    message_ids TEXT NOT NULL, moment_ids TEXT NOT NULL, created_at TEXT NOT NULL
);
"""


def migrate(conn):
    # Serialize migrations across dashboard/CLI processes, including the first open of an old db.
    conn.execute('BEGIN IMMEDIATE')
    with conn:
        for table, additions in EXTRA_COLUMNS.items():
            columns = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
            for key, spec in additions.items():
                if key not in columns:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {key} {spec}')
                    columns.add(key)
            fields = sorted(k for k in columns if not k.startswith(('feishu_', 'notion_'))
                            and k not in ('revision', 'status_dirty', 'customer_code', 'created_at', 'updated_at'))
            changed = ' OR '.join(f'NEW.{k} IS NOT OLD.{k}' for k in fields)
            conn.execute(f'DROP TRIGGER IF EXISTS {table}_business_revision')
            conn.execute(f'''CREATE TRIGGER {table}_business_revision
                AFTER UPDATE OF {','.join(fields)} ON {table} WHEN {changed}
                BEGIN UPDATE {table} SET revision=revision+1, feishu_dirty=1, notion_dirty=1
                WHERE rowid=NEW.rowid; END''')
        conn.execute("UPDATE customers SET customer_code='XM-'||upper(hex(randomblob(6))) WHERE customer_code=''")
    conn.executescript(EXTRA_SQL)


def refresh_next_followup(conn, wxid):
    task = conn.execute("""SELECT followup_date,followup_time_label,suggested_action,advice_confidence
        FROM followup_tasks WHERE wxid=? AND status='待处理'
        ORDER BY followup_date,CASE priority WHEN '🔴 高' THEN 0 WHEN '🟡 中' THEN 1 ELSE 2 END, id LIMIT 1""", (wxid,)).fetchone()
    values = tuple(task) if task else ('', '', '', '')
    conn.execute('''UPDATE customers SET next_followup_at=?,next_followup_label=?,ai_suggestion=?,
        advice_confidence=?,updated_at=? WHERE wxid=?''', (*values, now(), wxid))


def sync_manual_followup(conn, wxid, followup_date, label, action):
    customer = conn.execute('SELECT * FROM customers WHERE wxid=?', (wxid,)).fetchone()
    if not customer:
        raise ValueError('找不到客户')
    if not followup_date:
        conn.execute("""UPDATE followup_tasks SET status='已取消',status_dirty=1,updated_at=?
            WHERE source='manual' AND task_key='profile' AND wxid=? AND status IN ('待处理','暂缓')""", (now(), wxid))
    else:
        day = date_text(followup_date)
        conn.execute("""INSERT INTO followup_tasks(wxid,customer_name,source,task_key,is_locked,status_dirty,
                suggested_action,followup_date,followup_time_label,is_demo,created_at,updated_at)
            VALUES(?,?,'manual','profile',1,1,?,?,?,?,?,?)
            ON CONFLICT(wxid,source,task_key) WHERE task_key != '' DO UPDATE SET
                suggested_action=excluded.suggested_action,followup_date=excluded.followup_date,
                followup_time_label=excluded.followup_time_label,status='待处理',status_dirty=1,updated_at=excluded.updated_at""",
            (wxid, customer['customer_name'] or customer['wx_remark'] or customer['customer_code'],
             action or '跟进客户', day, label or day, customer['is_demo'], now(), now()))
    refresh_next_followup(conn, wxid)


def get_commitments(conn, wxid=None):
    return [dict(row) for row in conn.execute('''SELECT a.*,c.customer_name,c.is_demo FROM commitments a
        JOIN customers c ON c.wxid=a.wxid WHERE a.status='待履行' AND c.role='customer'
        AND (? IS NULL OR a.wxid=?) ORDER BY a.due_at='', a.due_at, a.id''', (wxid, wxid))]


def set_commitment_status(conn, commitment_id, status):
    if status not in ('已履行', '已取消', '待履行'):
        raise ValueError('无效的承诺状态')
    row = conn.execute('SELECT wxid FROM commitments WHERE id=?', (commitment_id,)).fetchone()
    if not row:
        return False
    conn.execute('UPDATE commitments SET status=?, updated_at=? WHERE id=?', (status, now(), commitment_id))
    new_status = {'已履行': '已完成', '待履行': '待处理', '已取消': '已取消'}[status]
    conn.execute("""UPDATE followup_tasks SET status=?,updated_at=?,status_dirty=1 WHERE wxid=? AND
        source='rule' AND task_key=?""", (new_status, now(), row['wxid'], f'commitment:{commitment_id}'))
    refresh_next_followup(conn, row['wxid'])
    return True


def record_commitment(conn, wxid, item, allowed_ids):
    mid = int(item['message_id'])
    owner = item['owner']
    content = str(item.get('content') or '').strip()
    evidence = str(item.get('evidence') or '').strip()
    due = str(item.get('due_at') or '').strip()
    if due:
        fmt = '%Y-%m-%d %H:%M' if len(due) > 10 else '%Y-%m-%d'
        due = dt.datetime.strptime(due, fmt).strftime(fmt)
    msg = conn.execute('SELECT content,direction FROM messages WHERE wxid=? AND id=?', (wxid, mid)).fetchone()
    if (mid not in allowed_ids or not msg or not evidence or evidence not in msg['content'] or not content
            or {'sales': 'me', 'customer': 'peer'}.get(owner) != msg['direction']):
        raise ValueError('承诺必须提供本次消息中与承诺方一致的原话和 ID')
    result = conn.execute('''INSERT INTO commitments(wxid,owner,content,due_at,message_id,evidence,created_at,updated_at)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING''', (wxid, owner, content, due, mid, evidence, now(), now()))
    if result.rowcount and due:
        name = conn.execute('SELECT customer_name FROM customers WHERE wxid=?', (wxid,)).fetchone()[0]
        label = '兑现承诺' if owner == 'sales' else '确认客户进度'
        conn.execute("""INSERT INTO followup_tasks(wxid,customer_name,source,task_key,task_type,is_locked,
            suggested_action,priority,followup_date,followup_time_label,trigger_reason,created_at,updated_at)
            VALUES(?,?,'rule',?,'承诺',1,?,?,?,?,?,?,?)""",
            (wxid, name, f'commitment:{result.lastrowid}', f'{label} · {content}',
             '🔴 高' if owner == 'sales' else '🟡 中', due[:10], due, f'{label} · {content}', now(), now()))
        refresh_next_followup(conn, wxid)


def workflow_summary(conn):
    row = conn.execute('SELECT run_id,started_at,finished_at,status,detail FROM workflow_runs ORDER BY rowid DESC LIMIT 1').fetchone()
    result = dict(row) if row else dict(status='idle', started_at='', finished_at='', detail='')
    source = conn.execute("SELECT value,updated_at FROM sync_state WHERE key='last_attempt_status'").fetchone()
    result['source_partial'] = bool(source and source['value']=='partial')
    base = " FROM messages m JOIN customers c USING(wxid) WHERE c.role NOT IN ('ignored','colleague') AND c.is_demo=0 AND m.is_demo=0 AND "
    result['pending_archive'] = conn.execute('SELECT COUNT(*)'+base+'m.archived=0').fetchone()[0] + conn.execute(
        'SELECT COUNT(*)'+base.replace('messages m', 'moments m')+'m.archived=0').fetchone()[0]
    result['pending_voices'] = conn.execute('SELECT COUNT(*)'+base+"m.msg_type='voice' AND (m.voice_transcribed=0 OR m.content LIKE '%无法识别或空白%')").fetchone()[0]
    enabled = [channel for channel in ('feishu','notion') if conn.execute(
        "SELECT 1 FROM app_settings WHERE key=? AND value='1'", (channel+'_auto_push',)).fetchone()]
    result['cloud_pending'] = 0
    for channel in enabled:
        for table in ('customers', 'followup_tasks'):
            result['cloud_pending'] += conn.execute(f'''SELECT COUNT(*) FROM {table} r JOIN customers c USING(wxid)
                WHERE c.role='customer' AND c.is_demo=0 AND r.is_demo=0 AND r.{channel}_dirty=1''').fetchone()[0]
    return result


def backup(db_path):
    directory = db_path.parent / 'backups'
    directory.mkdir(exist_ok=True, mode=0o700)
    filename = directory / f'{db_path.name}.{dt.date.today().isoformat()}.bak'
    if filename.exists():
        return filename
    tmp = directory / (uuid.uuid4().hex + '.tmp')
    try:
        with closing(sqlite3.connect(str(db_path))) as src, closing(sqlite3.connect(str(tmp))) as dest:
            src.backup(dest)
        tmp.replace(filename)
    finally:
        tmp.unlink(missing_ok=True)
    for old in sorted(directory.glob(f'{db_path.name}.????-??-??.bak'))[:-7]:
        old.unlink(missing_ok=True)
    return filename


def _parse_iso_naive(raw: str) -> dt.datetime:
    s = str(raw or '').strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    when = dt.datetime.fromisoformat(s)
    return when.astimezone().replace(tzinfo=None) if when.tzinfo else when


def import_records(conn, path, refresh_stats):
    """Import an authorized UTF-8 business export; never follow paths or commands inside the file."""
    with path.open(encoding='utf-8-sig', newline='') as source:
        if path.suffix.lower() == '.csv':
            rows = csv.DictReader(source)
        elif path.suffix.lower() == '.jsonl':
            rows = (json.loads(line) for line in source if line.strip())
        elif path.suffix.lower() == '.json':
            data = json.load(source)
            if isinstance(data, dict):
                rows = list(data.get('messages', []))
                for m in data.get('moments', []):
                    rows.append({**m, 'record_type': 'moment'} if isinstance(m, dict) else m)
            else:
                rows = data
        else:
            raise ValueError('支持 UTF-8 JSON、JSONL 和 CSV')
        inserted = skipped = moments_inserted = 0
        touched = set()
        moments_touched = set()
        with conn:
            for n, row in enumerate(rows, 1):
                if not isinstance(row, dict):
                    raise ValueError(f'第 {n} 条记录格式错误')
                wxid = str(row.get('contact_id') or row.get('wxid') or '').strip()
                is_moment = row.get('record_type') == 'moment' or 'sns_uid' in row or 'moment_id' in row
                if is_moment:
                    sns_uid = str(row.get('sns_uid') or row.get('moment_id') or '').strip()
                    content = row.get('content', '')
                    if not wxid or not sns_uid or not isinstance(content, str):
                        raise ValueError(f'第 {n} 条动态缺少有效联系人、动态 ID 或正文')
                    when = _parse_iso_naive(row.get('timestamp') or row.get('time_text') or '')
                    raw_comments = row.get('comments_json', row.get('interactions'))
                    if raw_comments is None and ('likes' in row or 'comments' in row or 'location' in row):
                        raw_comments = {k: row[k] for k in ('likes', 'comments', 'location') if k in row}
                    comments_str = (raw_comments if isinstance(raw_comments, str)
                                    else json.dumps(raw_comments if raw_comments is not None else [], ensure_ascii=False))
                    raw_media = row.get('media_json', row.get('media', []))
                    media_str = raw_media if isinstance(raw_media, str) else json.dumps(raw_media, ensure_ascii=False)
                    conn.execute("""INSERT INTO customers(wxid,role,customer_name,created_at,updated_at)
                        VALUES(?,'pending',?,?,?) ON CONFLICT(wxid) DO NOTHING""",
                        (wxid, row.get('contact_name') or row.get('author_nickname') or '', now(), now()))
                    result = conn.execute("""INSERT INTO moments(
                            wxid,sns_uid,author_nickname,create_time,time_text,content,comments_json,media_json,archived,created_at)
                        SELECT ?,?,?,?,?,?,?,?,0,?
                        WHERE EXISTS(SELECT 1 FROM customers WHERE wxid=? AND is_demo=0 AND role NOT IN ('ignored','colleague'))
                        ON CONFLICT(wxid,sns_uid) DO UPDATE SET
                            comments_json=excluded.comments_json,
                            archived=CASE WHEN moments.comments_json!=excluded.comments_json THEN 0 ELSE moments.archived END
                        WHERE moments.comments_json!=excluded.comments_json""",
                        (wxid, sns_uid, str(row.get('author_nickname') or row.get('contact_name') or ''),
                         int(when.timestamp()), when.isoformat(sep=' ', timespec='minutes'),
                         content, comments_str, media_str, now(), wxid))
                    if result.rowcount:
                        moments_inserted += 1
                        moments_touched.add(wxid)
                        conn.execute('DELETE FROM archive_batches WHERE wxid=?', (wxid,))
                    else:
                        skipped += 1
                    continue
                uid = str(row.get('message_id') or row.get('msg_uid') or '').strip()
                direction = row.get('direction') or {'customer':'peer','sales':'me'}.get(row.get('sender'))
                if not wxid or not uid or direction not in ('me','peer') or not isinstance(row.get('content'), str):
                    raise ValueError(f'第 {n} 条消息缺少有效联系人、消息 ID、方向或正文')
                when = _parse_iso_naive(row.get('timestamp') or row.get('time_text') or '')
                conn.execute("""INSERT INTO customers(wxid,role,customer_name,created_at,updated_at)
                    VALUES(?,'pending',?,?,?) ON CONFLICT(wxid) DO NOTHING""", (wxid,row.get('contact_name') or '',now(),now()))
                result = conn.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,created_at)
                    SELECT ?,?,?,?,?,'text',?,? WHERE EXISTS(SELECT 1 FROM customers WHERE wxid=? AND is_demo=0 AND role NOT IN ('ignored','colleague'))
                    ON CONFLICT(wxid,msg_uid) DO NOTHING""", (wxid,uid,int(when.timestamp()),when.isoformat(sep=' ',timespec='seconds'),direction,row['content'],now(),wxid))
                if result.rowcount:
                    inserted += 1
                    touched.add(wxid)
                else:
                    skipped += 1
            for wxid in touched:
                refresh_stats(conn, wxid)
            conn.execute("INSERT OR REPLACE INTO sync_state(key,value,updated_at) VALUES ('last_attempt_status','file_imported',?)", (now(),))
        return {'inserted':inserted, 'skipped':skipped, 'moments_inserted':moments_inserted, 'contacts':len(touched | moments_touched)}


def begin_run(conn):
    run_id = uuid.uuid4().hex
    with conn:
        conn.execute("""UPDATE workflow_runs SET status='failed',finished_at=?,detail='运行中断或超时'
            WHERE status='running' AND started_at<?""", (now(), (dt.datetime.now()-dt.timedelta(hours=4)).isoformat(sep=' ')))
        if conn.execute("SELECT 1 FROM workflow_runs WHERE status='running'").fetchone():
            raise ValueError('已有工作流运行中，禁止重复启动')
        conn.execute("INSERT INTO workflow_runs(run_id,started_at,status) VALUES(?,?,'running')", (run_id, now()))
    return run_id


def finish_run(conn, run_id, status, detail, cloud):
    info = workflow_summary(conn)
    if info.get('run_id') != run_id or info['status'] != 'running':
        raise ValueError('无对应的运行中批次')
    if status == 'success' and (any(info[k] for k in ('pending_archive','pending_voices','cloud_pending','source_partial'))
            or 'error' in cloud or any(not v.get('success') or v.get('errors') for v in cloud.values() if isinstance(v, dict))):
        status = 'partial'
        detail = (detail + ' · 数据覆盖不全、仍有待办或同步异常').strip(' ·')
    today = dt.date.today().isoformat()
    tomorrow = (dt.date.today()+dt.timedelta(days=1)).isoformat()
    def count(table, where, *params):
        return conn.execute(f"SELECT COUNT(*) FROM {table} a JOIN customers c USING(wxid) WHERE c.role='customer' AND c.is_demo=0 AND ({where})", params).fetchone()[0]
    snapshot = dict(date=today, status=status, finished_at=now(), detail=detail,
        new_customers=count('customers', 'substr(c.created_at,1,10)=?', today),
        active_customers=count('customers', 'substr(c.last_contact_at,1,10)=?', today),
        new_messages=count('messages', 'substr(a.time_text,1,10)=?', today),
        open_promises=count('commitments', "a.status='待履行'"),
        overdue=count('followup_tasks', "a.status='待处理' AND a.followup_date<?", today),
        tomorrow_drives=count('customers', "c.scheduled_test_drive_at=? AND c.test_drive_status='已预约试驾'", tomorrow),
        **{k:info[k] for k in ('pending_archive','pending_voices','cloud_pending')})
    with conn:
        conn.execute('UPDATE workflow_runs SET finished_at=?,status=?,detail=?,snapshot=? WHERE run_id=?',
                     (snapshot['finished_at'], status, detail, json.dumps(snapshot,ensure_ascii=False), run_id))
    return snapshot
