#!/usr/bin/env python3
"""
小米汽车销售本地 CRM 数据库管理工具 (SQLite 底座)

核心能力：
  - 客户资料库 (customers)：22 项销售画像字段 + 同事/客户角色隔离 + Notion/飞书双通道同步游标
  - 跟进任务库 (followup_tasks)：优先级、建议行动、跟进日期/时间、参考话术、状态 + 双通道同步游标
  - 聊天与朋友圈明细 (messages, moments)：增量去重、16kHz WAV 语音路径与转写状态
  - 配置存储 (app_settings)：面板保存的 Notion / 飞书密钥与自动推送开关（存储在本地 ~/.xiaomi-crm/crm.db，不进 Git）
  - 7 大高频视图查询：今日待跟进、已逾期、高意向客户、7天未联系、等待客户回复、即将试驾、已完成
"""
from __future__ import annotations

import argparse
from contextlib import closing
import datetime as dt
import hashlib
import json
import uuid

import crm_workflow as workflow
from crm_workflow import (get_commitments, set_commitment_status, workflow_summary,
                          refresh_next_followup, sync_manual_followup)
import math
import os
import pathlib
import sqlite3
import struct
import sys
import wave
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def default_crm_home() -> pathlib.Path:
    env_home = os.environ.get("XIAOMI_CRM_HOME")
    if env_home:
        return pathlib.Path(env_home).expanduser().resolve()
    return (pathlib.Path.home() / ".xiaomi-crm").resolve()


def resolve_db_path(explicit_db: str | None = None) -> pathlib.Path:
    if explicit_db:
        return pathlib.Path(explicit_db).expanduser().resolve()
    env_db = os.environ.get("XIAOMI_CRM_DB")
    if env_db:
        return pathlib.Path(env_db).expanduser().resolve()
    return default_crm_home() / "crm.db"


def now_iso() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return dt.date.today().strftime("%Y-%m-%d")


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS customers (
    wxid                     TEXT PRIMARY KEY,
    role                     TEXT NOT NULL DEFAULT 'unknown', -- customer | colleague | ignored | unknown
    customer_name            TEXT NOT NULL DEFAULT '',        -- 客户姓名（如：张先生）
    wx_remark                TEXT NOT NULL DEFAULT '',        -- 微信备注（如：演示-01-SU7）
    wx_nickname              TEXT NOT NULL DEFAULT '',        -- 微信昵称
    intent_model             TEXT NOT NULL DEFAULT '',        -- 意向车型（如：SU7 Max / YU7）
    intent_color             TEXT NOT NULL DEFAULT '',        -- 意向颜色（如：海湾蓝）
    budget_range             TEXT NOT NULL DEFAULT '',        -- 预算范围（如：30–35 万）
    purchase_timeline        TEXT NOT NULL DEFAULT '',        -- 购车时间（如：一个月内）
    purchase_purpose         TEXT NOT NULL DEFAULT '',        -- 购车用途（如：家庭通勤）
    current_car              TEXT NOT NULL DEFAULT '',        -- 当前车辆（如：宝马 3 系）
    is_trade_in              TEXT NOT NULL DEFAULT '待确认',  -- 是否置换（是 / 否 / 待确认）
    needs_loan               TEXT NOT NULL DEFAULT '待确认',  -- 是否需要贷款（是 / 否 / 待确认）
    competitors              TEXT NOT NULL DEFAULT '',        -- 关注竞品（如：Model 3、极氪 007）
    core_focus               TEXT NOT NULL DEFAULT '',        -- 核心关注点（如：续航、底盘、交付周期）
    main_concerns            TEXT NOT NULL DEFAULT '',        -- 主要顾虑（如：家人对安全性有疑虑）
    decision_makers          TEXT NOT NULL DEFAULT '',        -- 决策人（如：本人及爱人）
    test_drive_status        TEXT NOT NULL DEFAULT '未试驾',  -- 是否试驾（未试驾 / 已预约试驾 / 已试驾 / 二次试驾）
    scheduled_test_drive_at  TEXT NOT NULL DEFAULT '',        -- 预约试驾日期 YYYY-MM-DD
    sales_stage              TEXT NOT NULL DEFAULT '初步接触',-- 销售阶段
    intent_level             TEXT NOT NULL DEFAULT '',        -- 意向等级（S / A / B / C / D）
    last_contact_at          TEXT NOT NULL DEFAULT '',        -- 最后联系时间 YYYY-MM-DD HH:MM
    last_contact_ts          INTEGER NOT NULL DEFAULT 0,      -- 最后联系 Unix 秒
    awaiting_reply_status    TEXT NOT NULL DEFAULT '',        -- 回复状态（我方待回 / 等待客户回复 / 已收尾）
    next_followup_at         TEXT NOT NULL DEFAULT '',        -- 下次跟进日期 YYYY-MM-DD
    next_followup_label      TEXT NOT NULL DEFAULT '',        -- 下次跟进展示文案（如：明天 10:00）
    ai_suggestion            TEXT NOT NULL DEFAULT '',        -- AI 建议（如：邀请夫妻共同试驾）
    ai_confidence            TEXT NOT NULL DEFAULT '',        -- AI 置信度（高 / 中 / 低）
    moments_insights         TEXT NOT NULL DEFAULT '',        -- 朋友圈近期动态线索摘要
    profile_notes            TEXT NOT NULL DEFAULT '',        -- 补充画像纪要
    persona_tags             TEXT NOT NULL DEFAULT '',        -- 人物画像标签（顿号分隔，如：数码极客、二胎宝爸、参数党）
    occupation_family        TEXT NOT NULL DEFAULT '',        -- 职业背景与家庭结构
    hobbies_interests        TEXT NOT NULL DEFAULT '',        -- 兴趣爱好与生活方式（从长期聊天+朋友圈沉淀）
    comm_habits              TEXT NOT NULL DEFAULT '',        -- 作息活跃时段与沟通偏好（如：晚20点后活跃，偏好直接给数据）
    decision_style           TEXT NOT NULL DEFAULT '',        -- 性格特征与决策风格（如：理性技术流，重性价比与家人认可）
    persona_summary          TEXT NOT NULL DEFAULT '',        -- 立体人物侧写与销售相处心法（长期累积）
    triage_reason            TEXT NOT NULL DEFAULT '',        -- AI 无法识别/待人工分类的原因说明
    notion_page_id           TEXT NOT NULL DEFAULT '',        -- Notion Page ID
    notion_dirty             INTEGER NOT NULL DEFAULT 1,      -- 1=有变更待推 Notion
    feishu_record_id         TEXT NOT NULL DEFAULT '',        -- 飞书多维表格 Record ID
    feishu_dirty             INTEGER NOT NULL DEFAULT 1,      -- 1=有变更待推飞书
    is_demo                  INTEGER NOT NULL DEFAULT 0,      -- 1=演示样例数据（可一键清理）
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_customers_role ON customers(role);
CREATE INDEX IF NOT EXISTS idx_customers_intent ON customers(intent_level);
CREATE INDEX IF NOT EXISTS idx_customers_last_ts ON customers(last_contact_ts);

CREATE TABLE IF NOT EXISTS followup_tasks (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid                 TEXT NOT NULL,
    customer_name        TEXT NOT NULL DEFAULT '',            -- 客户（如：张先生）
    priority             TEXT NOT NULL DEFAULT '🟡 中',       -- 优先级（🔴 高 / 🟡 中 / 🟢 低）
    suggested_action     TEXT NOT NULL,                       -- 建议行动（如：确认周末二次试驾）
    followup_date        TEXT NOT NULL,                       -- 标准日期 YYYY-MM-DD
    followup_time_label  TEXT NOT NULL DEFAULT '',            -- 展示时间（如：今天上午 / 明天）
    status               TEXT NOT NULL DEFAULT '待处理',      -- 状态（待处理 / 已完成 / 暂缓）
    suggested_script     TEXT NOT NULL DEFAULT '',            -- 推荐微信跟进话术
    trigger_reason       TEXT NOT NULL DEFAULT '',            -- 触发依据
    batch_date           TEXT NOT NULL DEFAULT '',            -- 生成批次日期 YYYY-MM-DD
    notion_page_id       TEXT NOT NULL DEFAULT '',            -- Notion Page ID
    notion_dirty         INTEGER NOT NULL DEFAULT 1,          -- 1=有变更待推 Notion
    feishu_record_id     TEXT NOT NULL DEFAULT '',            -- 飞书多维表格 Record ID
    feishu_dirty         INTEGER NOT NULL DEFAULT 1,          -- 1=有变更待推飞书
    is_demo              INTEGER NOT NULL DEFAULT 0,          -- 1=演示样例数据
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    FOREIGN KEY (wxid) REFERENCES customers(wxid) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_date ON followup_tasks(status, followup_date);
CREATE INDEX IF NOT EXISTS idx_tasks_wxid ON followup_tasks(wxid);

CREATE TABLE IF NOT EXISTS messages (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid               TEXT NOT NULL,
    msg_uid            TEXT NOT NULL,
    local_id           INTEGER NOT NULL DEFAULT 0,
    create_time        INTEGER NOT NULL,
    time_text          TEXT NOT NULL,
    direction          TEXT NOT NULL,                         -- me | peer
    msg_type           TEXT NOT NULL,                         -- text | voice | image | file | app | other
    raw_type           INTEGER NOT NULL DEFAULT 0,
    content            TEXT NOT NULL DEFAULT '',              -- 文本或语音转写后的正文
    voice_wav_path     TEXT NOT NULL DEFAULT '',              -- 解码后的 16kHz WAV 路径
    voice_transcribed  INTEGER NOT NULL DEFAULT 1,            -- 语音消息：0=待转写，1=已转写
    media_path         TEXT NOT NULL DEFAULT '',              -- 图片或附件本地路径
    archived           INTEGER NOT NULL DEFAULT 0,            -- 0=待归档子代理处理，1=已归档
    is_demo            INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL,
    UNIQUE(wxid, msg_uid)
);

CREATE INDEX IF NOT EXISTS idx_messages_wxid_time ON messages(wxid, create_time);
CREATE INDEX IF NOT EXISTS idx_messages_archived ON messages(archived);
CREATE INDEX IF NOT EXISTS idx_messages_voice_pending ON messages(voice_transcribed) WHERE voice_transcribed = 0;

CREATE TABLE IF NOT EXISTS moments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid             TEXT NOT NULL,
    sns_uid          TEXT NOT NULL,
    author_nickname  TEXT NOT NULL DEFAULT '',
    create_time      INTEGER NOT NULL,
    time_text        TEXT NOT NULL,
    content          TEXT NOT NULL DEFAULT '',
    comments_json    TEXT NOT NULL DEFAULT '[]',
    media_json       TEXT NOT NULL DEFAULT '[]',
    archived         INTEGER NOT NULL DEFAULT 0,
    is_demo          INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    UNIQUE(wxid, sns_uid)
);

CREATE INDEX IF NOT EXISTS idx_moments_wxid_time ON moments(wxid, create_time);
CREATE INDEX IF NOT EXISTS idx_moments_archived ON moments(archived);

CREATE TABLE IF NOT EXISTS sync_state (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
"""


CUSTOMER_UPDATABLE_FIELDS = [
    "role",
    "customer_name",
    "wx_remark",
    "wx_nickname",
    "intent_model",
    "intent_color",
    "budget_range",
    "purchase_timeline",
    "purchase_purpose",
    "current_car",
    "is_trade_in",
    "needs_loan",
    "competitors",
    "core_focus",
    "main_concerns",
    "decision_makers",
    "test_drive_status",
    "scheduled_test_drive_at",
    "sales_stage",
    "intent_level",
    "last_contact_at",
    "last_contact_ts",
    "awaiting_reply_status",
    "next_followup_at",
    "next_followup_label",
    "ai_suggestion",
    "ai_confidence",
    "moments_insights",
    "profile_notes",
    "persona_tags",
    "occupation_family",
    "hobbies_interests",
    "comm_habits",
    "decision_style",
    "persona_summary",
    "triage_reason",
]


def _ensure_migrations(conn: sqlite3.Connection) -> None:
    """对旧版本库平滑补齐新增列（如飞书同步字段、演示数据标识、用户画像与待分类原因）。"""
    migrations = [
        ("customers", "persona_tags", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "occupation_family", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "hobbies_interests", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "comm_habits", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "decision_style", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "persona_summary", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "triage_reason", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "feishu_record_id", "TEXT NOT NULL DEFAULT ''"),
        ("customers", "feishu_dirty", "INTEGER NOT NULL DEFAULT 1"),
        ("customers", "is_demo", "INTEGER NOT NULL DEFAULT 0"),
        ("followup_tasks", "feishu_record_id", "TEXT NOT NULL DEFAULT ''"),
        ("followup_tasks", "feishu_dirty", "INTEGER NOT NULL DEFAULT 1"),
        ("followup_tasks", "is_demo", "INTEGER NOT NULL DEFAULT 0"),
        ("messages", "is_demo", "INTEGER NOT NULL DEFAULT 0"),
        ("moments", "is_demo", "INTEGER NOT NULL DEFAULT 0"),
    ]
    for table, col, definition in migrations:
        existing_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")


def connect_db(db_path: pathlib.Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        conn.row_factory = sqlite3.Row
        legacy = conn.execute('PRAGMA user_version').fetchone()[0] < 2
        if legacy and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='customers'").fetchone():
            workflow.backup(db_path)
        conn.executescript(SCHEMA_SQL)
        if legacy:
            _ensure_migrations(conn)
            workflow.migrate(conn)
            conn.execute('PRAGMA user_version=2')
    except BaseException:
        conn.close()
        raise
    return conn


def get_settings(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    return {str(r["key"]): str(r["value"]) for r in rows}


def set_settings(conn: sqlite3.Connection, updates: dict[str, Any]) -> None:
    ts = now_iso()
    with conn:
        for k, v in updates.items():
            if v is None:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
                (str(k), str(v), ts),
            )


def maybe_auto_cloud_push(db_path: pathlib.Path, *, finishing: bool = False) -> dict[str, Any]:
    """若设置中开启了 Notion / 飞书自动推送，在归档或参谋写入后自动触发增量推送。"""
    with closing(connect_db(db_path)) as conn:
        cfg = get_settings(conn)
        if conn.execute("SELECT 1 FROM workflow_runs WHERE status='running' AND started_at>=datetime('now','localtime','-4 hours')").fetchone() and not finishing:
            return {'deferred': True}
    results: dict[str, Any] = {}
    for channel in ('notion', 'feishu'):
        if cfg.get(channel + '_auto_push') != '1':
            continue
        try:
            import cloud_sync
            results[channel] = getattr(cloud_sync, 'sync_' + channel)(db_path)
        except Exception as exc:
            results[channel] = {'success': False, 'errors': [str(exc)]}
    return results


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def read_json_input(file_path: str | None) -> Any:
    if file_path and file_path != "-":
        raw = pathlib.Path(file_path).read_text(encoding="utf-8-sig")
    else:
        raw = sys.stdin.read()
    return json.loads(raw)


def refresh_contact_stats(conn: sqlite3.Connection, wxid: str) -> None:
    row = conn.execute(
        "SELECT create_time, time_text, direction FROM messages WHERE wxid = ? ORDER BY create_time DESC, id DESC LIMIT 1",
        (wxid,),
    ).fetchone()
    if not row:
        return
    last_ts = int(row["create_time"])
    last_at = str(row["time_text"])[:16]
    awaiting = "我方待回" if row["direction"] == "peer" else "等待客户回复"
    conn.execute(
        """
        UPDATE customers
           SET last_contact_ts = CASE WHEN ? >= last_contact_ts THEN ? ELSE last_contact_ts END,
               last_contact_at = CASE WHEN ? >= last_contact_ts THEN ? ELSE last_contact_at END,
               awaiting_reply_status = CASE WHEN awaiting_reply_status = '已收尾' AND last_contact_ts >= ? THEN awaiting_reply_status ELSE ? END,
               updated_at = ?
         WHERE wxid = ?
        """,
        (last_ts, last_ts, last_ts, last_at, last_ts, awaiting, now_iso(), wxid),
    )


def query_view(conn: sqlite3.Connection, view: str, search: str = "") -> list[dict[str, Any]]:
    today = today_str()
    stale_ts = int(dt.datetime.now().timestamp()) - 7 * 86400
    kw = f"%{search.strip()}%" if search.strip() else ""

    if view in ("today", "overdue", "completed", "all_tasks"):
        where = ["c.role = 'customer'", "t.status != '已取消'"]
        params: list[Any] = []
        if view == "today":
            where.append("t.status = '待处理' AND t.followup_date = ?")
            params.append(today)
        elif view == "overdue":
            where.append("t.status = '待处理' AND t.followup_date < ?")
            params.append(today)
        elif view == "completed":
            where.append("t.status = '已完成'")
        if kw:
            where.append("(t.customer_name LIKE ? OR t.suggested_action LIKE ? OR c.wx_remark LIKE ? OR c.intent_model LIKE ?)")
            params.extend([kw, kw, kw, kw])
        sql = f"""
            SELECT t.*, c.customer_code, c.wx_remark, c.intent_model, c.intent_color, c.intent_level,
                   c.sales_stage, c.awaiting_reply_status, c.last_contact_at,
                   c.persona_tags, c.comm_habits, c.hobbies_interests
              FROM followup_tasks t
              LEFT JOIN customers c ON c.wxid = t.wxid
             WHERE {' AND '.join(where)}
             ORDER BY
               CASE t.status WHEN '待处理' THEN 0 WHEN '暂缓' THEN 1 ELSE 2 END,
               CASE t.priority WHEN '🔴 高' THEN 0 WHEN '🟡 中' THEN 1 ELSE 2 END,
               t.followup_date ASC, t.id DESC
             LIMIT 200
        """
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    where_c = ["role = 'customer'"]
    params_c: list[Any] = []
    if view == "high_intent":
        where_c.append("intent_level IN ('S', 'A') AND sales_stage NOT IN ('已交付', '暂缓或战败')")
    elif view == "stale_7d":
        where_c.append("last_contact_ts > 0 AND last_contact_ts <= ? AND sales_stage NOT IN ('已交付', '暂缓或战败')")
        params_c.append(stale_ts)
    elif view == "awaiting_customer":
        where_c.append("awaiting_reply_status = '等待客户回复' AND sales_stage NOT IN ('已交付', '暂缓或战败')")
    elif view == "upcoming_test_drive":
        where_c.append("(test_drive_status = '已预约试驾' OR (scheduled_test_drive_at != '' AND scheduled_test_drive_at >= ?))")
        params_c.append(today)
    elif view in ("pending", "unclassified"):
        where_c = ["role IN ('pending', 'unknown')"]
    elif view in ("excluded", "colleagues"):
        where_c = ["role IN ('colleague', 'ignored')"]
    elif view == "all_contacts":
        where_c = ["1=1"]

    if kw:
        where_c.append(
            "(customer_name LIKE ? OR wx_remark LIKE ? OR wx_nickname LIKE ? OR intent_model LIKE ? OR main_concerns LIKE ? OR competitors LIKE ? OR customer_code LIKE ?)"
        )
        params_c.extend([kw] * 7)

    order_by = (
        "scheduled_test_drive_at ASC"
        if view == "upcoming_test_drive"
        else "last_contact_ts ASC"
        if view == "stale_7d"
        else "CASE intent_level WHEN 'S' THEN 0 WHEN 'A' THEN 1 WHEN 'B' THEN 2 WHEN 'C' THEN 3 ELSE 4 END, last_contact_ts DESC"
    )
    sql_c = f"SELECT * FROM customers WHERE {' AND '.join(where_c)} ORDER BY {order_by} LIMIT 300"
    return [dict(r) for r in conn.execute(sql_c, params_c).fetchall()]


def seed_demo_data(db_path: pathlib.Path) -> dict[str, Any]:
    """生成一套贴近真实小米汽车门店场景的演示数据（5 位客户 + 1 位同事 + 可播放 WAV 语音 + 朋友圈 + 跟进任务）。"""
    crm_home = db_path.parent
    voice_dir = crm_home / "media" / "voices" / "demo_zhang"
    voice_dir.mkdir(parents=True, exist_ok=True)
    demo_wav = voice_dir / "demo_voice.wav"
    if not demo_wav.exists():
        # 生成一段悦耳的 1.2 秒提示音 WAV 供前端播放器直接试听验证
        sr = 16000
        frames = bytearray()
        for i in range(int(sr * 1.2)):
            freq = 523.25 if i < sr * 0.6 else 659.25
            env = min(1.0, i / 800.0) * max(0.0, 1.0 - (i / (sr * 1.2)) * 0.7)
            val = int(9000 * env * math.sin(2 * math.pi * freq * i / sr))
            frames.extend(struct.pack("<h", val))
        with wave.open(str(demo_wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            wf.writeframes(bytes(frames))

    now = dt.datetime.now()
    today = now.strftime("%Y-%m-%d")
    yesterday_dt = now - dt.timedelta(days=1)
    yesterday = yesterday_dt.strftime("%Y-%m-%d")
    tomorrow = (now + dt.timedelta(days=1)).strftime("%Y-%m-%d")
    next_sat = (now + dt.timedelta(days=2)).strftime("%Y-%m-%d")
    next_mon = (now + dt.timedelta(days=4)).strftime("%Y-%m-%d")
    eight_days_ago_dt = now - dt.timedelta(days=8)
    ts_now = now_iso()

    demo_customers = [
        {
            "wxid": "demo_wxid_zhang",
            "role": "customer",
            "customer_name": "张先生",
            "wx_remark": "演示-01-SU7Max",
            "wx_nickname": "示例客户 01",
            "intent_model": "SU7 Max",
            "intent_color": "海湾蓝",
            "budget_range": "30–35 万",
            "purchase_timeline": "一个月内",
            "purchase_purpose": "家庭通勤",
            "current_car": "宝马 3 系",
            "is_trade_in": "是",
            "needs_loan": "待确认",
            "competitors": "Model 3、极氪 007",
            "core_focus": "续航、底盘、交付周期",
            "main_concerns": "家人对电车安全性有疑虑",
            "decision_makers": "本人及爱人",
            "test_drive_status": "已试驾",
            "scheduled_test_drive_at": next_sat,
            "sales_stage": "深度考虑",
            "intent_level": "A",
            "last_contact_at": yesterday_dt.strftime("%Y-%m-%d 16:32"),
            "last_contact_ts": int(yesterday_dt.replace(hour=16, minute=32).timestamp()),
            "awaiting_reply_status": "我方待回",
            "next_followup_at": today,
            "next_followup_label": "今天上午",
            "ai_suggestion": "邀请夫妻周末共同二次试驾",
            "ai_confidence": "高",
            "moments_insights": "今早晒一家三口湖边露营，吐槽老宝马3系后备箱装不下露营推车",
            "profile_notes": "本人对 SU7 Max 动力与底盘非常认可，卡点在爱人未上车体验且担心碰撞安全。",
            "persona_tags": "已婚有娃、户外露营控、操控玩家、重视家人感受",
            "occupation_family": "家庭用车，周末家庭出行频繁",
            "hobbies_interests": "精致露营、自驾游、汽车机械素质与驾驶质感",
            "comm_habits": "下午 16:00–17:00 及周末早晨活跃，习惯发语音沟通，语气随和重情面",
            "decision_style": "体验驱动+家庭共识型，自己已心动但必须拿到爱人安全认可才会拍板",
            "persona_summary": "顾家且懂车的增换购车主。切忌单向催他本人下定，多从『带嫂子孩子露营的空间便利与主动安全冗余』切入，到店试驾建议备好儿童安全座椅和热饮。",
        },
        {
            "wxid": "demo_wxid_li",
            "role": "customer",
            "customer_name": "李女士",
            "wx_remark": "演示-02-YU7",
            "wx_nickname": "示例客户 02",
            "intent_model": "YU7 Max",
            "intent_color": "霞光紫",
            "budget_range": "28–33 万",
            "purchase_timeline": "一周内",
            "purchase_purpose": "接送孩子与市区上下班",
            "current_car": "奥迪 Q3",
            "is_trade_in": "否",
            "needs_loan": "是",
            "competitors": "Model Y、蔚来 ES6",
            "core_focus": "金融免息方案、防晒隔热、自动泊车",
            "main_concerns": "在算首付5成与3年低息月供差额",
            "decision_makers": "本人拍板",
            "test_drive_status": "已试驾",
            "scheduled_test_drive_at": "",
            "sales_stage": "议价促单",
            "intent_level": "S",
            "last_contact_at": yesterday_dt.strftime("%Y-%m-%d 20:15"),
            "last_contact_ts": int(yesterday_dt.replace(hour=20, minute=15).timestamp()),
            "awaiting_reply_status": "我方待回",
            "next_followup_at": today,
            "next_followup_label": "今天上午",
            "ai_suggestion": "发送首付15万3年期金融明细表促锁单",
            "ai_confidence": "高",
            "moments_insights": "昨晚点赞了小米汽车霞光紫实拍图，购车意愿极强",
            "profile_notes": "试驾完自动泊车当场表示满意，昨晚主动问 15 万首付月供明细，准锁单客户。",
        },
        {
            "wxid": "demo_wxid_wang",
            "role": "customer",
            "customer_name": "王先生",
            "wx_remark": "演示-03-SU7Pro",
            "wx_nickname": "示例客户 03",
            "intent_model": "SU7 Pro",
            "intent_color": "雅灰",
            "budget_range": "24–26 万",
            "purchase_timeline": "一个月内",
            "purchase_purpose": "跨城通勤（城际）",
            "current_car": "凯美瑞混动",
            "is_trade_in": "是",
            "needs_loan": "否",
            "competitors": "智界 S7、小鹏 P7+",
            "core_focus": "高速 NOA 智驾、长续航、二手车置换估值",
            "main_concerns": "官方合作二手车商初评比心理价低 6000 元",
            "decision_makers": "本人",
            "test_drive_status": "已试驾",
            "scheduled_test_drive_at": "",
            "sales_stage": "议价促单",
            "intent_level": "A",
            "last_contact_at": yesterday_dt.strftime("%Y-%m-%d 14:10"),
            "last_contact_ts": int(yesterday_dt.replace(hour=14, minute=10).timestamp()),
            "awaiting_reply_status": "等待客户回复",
            "next_followup_at": today,
            "next_followup_label": "今天下午",
            "ai_suggestion": "同步第二家精品车商复评结果+置换补贴",
            "ai_confidence": "高",
            "moments_insights": "前天发高速堵车照片感叹开长途腰酸",
            "profile_notes": "全款购车，只要凯美瑞置换价接近 9.5 万即可下定。",
        },
        {
            "wxid": "demo_wxid_chen",
            "role": "customer",
            "customer_name": "陈先生",
            "wx_remark": "演示-04-SU7",
            "wx_nickname": "示例客户 04",
            "intent_model": "SU7 Pro",
            "intent_color": "橄榄绿",
            "budget_range": "23–26 万",
            "purchase_timeline": "三个月内",
            "purchase_purpose": "个人首辆车代步",
            "current_car": "首购无车",
            "is_trade_in": "否",
            "needs_loan": "是",
            "competitors": "Model 3 后驱版",
            "core_focus": "车机米家生态互联、830km CLTC 续航",
            "main_concerns": "担心本地拍牌/新能源额度审核周期",
            "decision_makers": "本人",
            "test_drive_status": "已预约试驾",
            "scheduled_test_drive_at": tomorrow,
            "sales_stage": "邀约试驾",
            "intent_level": "A",
            "last_contact_at": eight_days_ago_dt.strftime("%Y-%m-%d 18:40"),
            "last_contact_ts": int(eight_days_ago_dt.timestamp()),
            "awaiting_reply_status": "等待客户回复",
            "next_followup_at": yesterday,
            "next_followup_label": "昨天（已逾期）",
            "ai_suggestion": "发送新能源绿牌申领流程+确认明日试驾",
            "ai_confidence": "中",
            "moments_insights": "全屋米家智能家居重度用户，晒过新房装修米家面板",
            "profile_notes": "已超过 7 天未互动，且预约了明天试驾，需立即提醒确认。",
        },
        {
            "wxid": "demo_wxid_zhao",
            "role": "customer",
            "customer_name": "赵女士",
            "wx_remark": "演示-05-SU7",
            "wx_nickname": "示例客户 05",
            "intent_model": "SU7",
            "intent_color": "流金粉",
            "budget_range": "21–23 万",
            "purchase_timeline": "三个月内",
            "purchase_purpose": "个人市区代步",
            "current_car": "首购无车",
            "is_trade_in": "否",
            "needs_loan": "待确认",
            "competitors": "MINI 电动、蔚来 ET5T",
            "core_focus": "颜值配色、化妆镜防晒、交付等待时长",
            "main_concerns": "近期在外地出差两周暂无法到店",
            "decision_makers": "父母支持首付",
            "test_drive_status": "未试驾",
            "scheduled_test_drive_at": "",
            "sales_stage": "需求沟通",
            "intent_level": "B",
            "last_contact_at": yesterday_dt.strftime("%Y-%m-%d 11:20"),
            "last_contact_ts": int(yesterday_dt.replace(hour=11, minute=20).timestamp()),
            "awaiting_reply_status": "已收尾",
            "next_followup_at": next_mon,
            "next_followup_label": "下周一",
            "ai_suggestion": "等客户下周一出差返回后邀约到店看实车色",
            "ai_confidence": "高",
            "moments_insights": "定位外地出差中",
            "profile_notes": "明确告知下周一返回，期间勿频繁打扰。",
        },
        {
            "wxid": "demo_wxid_colleague",
            "role": "colleague",
            "customer_name": "模拟同事",
            "wx_remark": "演示-交付",
            "wx_nickname": "示例同事 01",
            "intent_model": "",
            "intent_color": "",
            "budget_range": "",
            "purchase_timeline": "",
            "purchase_purpose": "",
            "current_car": "",
            "is_trade_in": "待确认",
            "needs_loan": "待确认",
            "competitors": "",
            "core_focus": "",
            "main_concerns": "",
            "decision_makers": "",
            "test_drive_status": "未试驾",
            "scheduled_test_drive_at": "",
            "sales_stage": "初步接触",
            "intent_level": "",
            "last_contact_at": yesterday_dt.strftime("%Y-%m-%d 19:00"),
            "last_contact_ts": int(yesterday_dt.replace(hour=19, minute=0).timestamp()),
            "awaiting_reply_status": "已收尾",
            "next_followup_at": "",
            "next_followup_label": "",
            "ai_suggestion": "",
            "ai_confidence": "",
            "moments_insights": "",
            "profile_notes": "门店交付同事（AI 已自动识别并过滤出销售视图）",
        },
    ]

    demo_tasks = [
        {
            "wxid": "demo_wxid_zhang",
            "customer_name": "张先生",
            "priority": "🔴 高",
            "suggested_action": "确认周末夫妻二次试驾",
            "followup_date": today,
            "followup_time_label": "今天上午",
            "status": "待处理",
            "suggested_script": "张先生，周六上午您和家人方便再来试驾吗？这次可以一起试试后排乘坐感受，也看看平时露营的装备怎么放。",
            "trigger_reason": "上次试驾后，家人对安全性还有疑问。先确认时间，再准备相关资料。",
        },
        {
            "wxid": "demo_wxid_li",
            "customer_name": "李女士",
            "priority": "🔴 高",
            "suggested_action": "回复 15 万首付金融方案",
            "followup_date": today,
            "followup_time_label": "今天上午",
            "status": "待处理",
            "suggested_script": "李女士，您昨晚提到的首付 15 万、分 36 期，我会把月供和总利息分开列好，方便您比较。还需要对比一下其他期限吗？",
            "trigger_reason": "S级准锁单客户昨晚 20:15 主动索要首付月供明细，处于我方待回状态。",
        },
        {
            "wxid": "demo_wxid_wang",
            "customer_name": "王先生",
            "priority": "🟡 中",
            "suggested_action": "确认置换复评估价结果",
            "followup_date": today,
            "followup_time_label": "今天下午",
            "status": "待处理",
            "suggested_script": "王先生，上次您提到凯美瑞的估价和预期还有些差距。复评结果出来后，我把车价和置换权益分开列给您，您看可以吗？",
            "trigger_reason": "全款高意向客户，唯一卡点在旧车置换差价 6000 元。",
        },
        {
            "wxid": "demo_wxid_chen",
            "customer_name": "陈先生",
            "priority": "🔴 高",
            "suggested_action": "发送绿牌流程并确认明日试驾",
            "followup_date": yesterday,
            "followup_time_label": "昨天（已逾期）",
            "status": "待处理",
            "suggested_script": "陈工您好！好几天没打扰您，明天下午两点咱们约的 SU7 Pro 试驾您时间还照旧吗？另外把本地新能源绿牌线上联审的 3 步一图流发您参考，全程我们在系统里就能协办。",
            "trigger_reason": "已满 8 天未联系，且明天就是预约试驾日，跟进任务已逾期 1 天需优先补回。",
        },
        {
            "wxid": "demo_wxid_zhao",
            "customer_name": "赵女士",
            "priority": "🟢 低",
            "suggested_action": "等待客户外地出差结束",
            "followup_date": next_mon,
            "followup_time_label": "下周一",
            "status": "暂缓",
            "suggested_script": "赵小姐回本地啦？这周店里刚到了一台流金粉展车，光线底下特别漂亮，看您哪天下班顺路过来坐坐～",
            "trigger_reason": "客户明确告知在外地出差下周一返回，本周保持克制不打扰。",
        },
    ]


    with closing(connect_db(db_path)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute("SELECT 1 FROM customers WHERE is_demo=0 AND wxid GLOB 'demo_wxid_*'").fetchone():
            raise ValueError('真实客户使用了演示编号，不可加载演示数据')
        conn.execute("DELETE FROM followup_tasks WHERE is_demo = 1")
        conn.execute("DELETE FROM messages WHERE is_demo = 1")
        conn.execute("DELETE FROM moments WHERE is_demo = 1")
        conn.execute("DELETE FROM customers WHERE is_demo = 1")

        for c in demo_customers:
            cols = [*c.keys(), "notion_dirty", "feishu_dirty", "is_demo", "created_at", "updated_at"]
            placeholders = ",".join("?" for _ in cols)
            conn.execute(
                f"INSERT OR REPLACE INTO customers ({','.join(cols)}) VALUES ({placeholders})",
                [*c.values(), 1, 1, 1, ts_now, ts_now],
            )

        for t in demo_tasks:
            conn.execute(
                """
                INSERT INTO followup_tasks (
                    wxid, customer_name, priority, suggested_action, followup_date, followup_time_label,
                    status, suggested_script, trigger_reason, batch_date,
                    notion_dirty, feishu_dirty, is_demo, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 1, ?, ?)
                """,
                (
                    t["wxid"],
                    t["customer_name"],
                    t["priority"],
                    t["suggested_action"],
                    t["followup_date"],
                    t["followup_time_label"],
                    t["status"],
                    t["suggested_script"],
                    t["trigger_reason"],
                    today,
                    ts_now,
                    ts_now,
                ),
            )

        # 为张先生与李女士写入真实感聊天与语音转写、朋友圈样例
        t_base = int(yesterday_dt.replace(hour=16, minute=10).timestamp())
        demo_msgs = [
            (
                "demo_wxid_zhang",
                "dm_1",
                t_base,
                yesterday_dt.strftime("%Y-%m-%d 16:10:00"),
                "peer",
                "text",
                "小陈，上周试完海湾蓝那台 SU7 Max 我自己挺心动的，底盘质感比我现开这台宝马3系扎实不少，预算30到35万没问题。",
                "",
            ),
            (
                "demo_wxid_zhang",
                "dm_2",
                t_base + 180,
                yesterday_dt.strftime("%Y-%m-%d 16:13:00"),
                "me",
                "text",
                "张哥眼光真准！SU7 Max 带闭式双腔空悬+CDC，开起来确实很跟手。您旧车3系咱们店里还能直接走官方置换补贴。",
                "",
            ),
            (
                "demo_wxid_zhang",
                "dm_3",
                t_base + 1320,
                yesterday_dt.strftime("%Y-%m-%d 16:32:00"),
                "peer",
                "voice",
                "[语音转写] 不过回家跟我老婆商量了一下，她看了网上一些新能源新闻还是对安全性有点疑虑，而且我也在顺带看 Model 3 和极氪 007，打算一个月内定下来。",
                str(demo_wav),
            ),
            (
                "demo_wxid_li",
                "dm_4",
                t_base + 14700,
                yesterday_dt.strftime("%Y-%m-%d 20:15:00"),
                "peer",
                "text",
                "霞光紫的 YU7 Max 我决定要了，如果首付付 15 万、分 3 年期的话，月供和利息大概是多少？明天上午发我算一下。",
                "",
            ),
        ]
        for wxid, uid, cts, ttxt, direc, mtype, body, wavp in demo_msgs:
            conn.execute(
                """
                INSERT OR REPLACE INTO messages (
                    wxid, msg_uid, local_id, create_time, time_text, direction, msg_type,
                    content, voice_wav_path, voice_transcribed, archived, is_demo, created_at
                ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, 1, 1, 1, ?)
                """,
                (wxid, uid, cts, ttxt, direc, mtype, body, wavp, ts_now),
            )

        conn.execute(
            """
            INSERT OR REPLACE INTO moments (
                wxid, sns_uid, author_nickname, create_time, time_text, content, archived, is_demo, created_at
            ) VALUES (?, 'dsns_1', '示例客户 01', ?, ?, '周末带老婆孩子去湖边露营吹吹风⛺，就是老三系后备箱真塞不下露营车和天幕了😂', 1, 1, ?)
            """,
            ("demo_wxid_zhang", int(now.replace(hour=8, minute=15).timestamp()), f"{today} 08:15", ts_now),
        )

        for who, uid, hours, task, text, content in [
            ('li','dm_5','10:30','回复 15 万首付金融方案','好的，明早十点半前给您发月供对比。','发送月供与总利息对比'),
            ('wang','dm_6','15:00','确认置换复评估价结果','明天下午三点前给您回复复评进度。','回复凯美瑞置换复评进度'),
        ]:
            wxid = 'demo_wxid_' + who
            mid = conn.execute('''INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,archived,is_demo,created_at)
                VALUES(?,?,?,?,'me','text',?,1,1,?)''', (wxid,uid,t_base+15000,yesterday+' 20:20:00',text,ts_now)).lastrowid
            cid = conn.execute('''INSERT INTO commitments(wxid,owner,content,due_at,message_id,evidence,created_at,updated_at)
                VALUES(?,'sales',?,?,?,?,?,?)''', (wxid,content,today+' '+hours,mid,text,ts_now,ts_now)).lastrowid
            conn.execute("""UPDATE followup_tasks SET source='rule',task_key=?,task_type='承诺',followup_time_label=?
                WHERE wxid=? AND is_demo=1 AND suggested_action=?""", (f'commitment:{cid}',hours,wxid,task))
    return {"success": True, "seeded_customers": 5, "seeded_colleagues": 1, "seeded_tasks": len(demo_tasks)}


def clear_demo_data(db_path: pathlib.Path) -> dict[str, Any]:
    with closing(connect_db(db_path)) as conn, conn:
        t_del = conn.execute("DELETE FROM followup_tasks WHERE is_demo = 1").rowcount
        conn.execute("DELETE FROM messages WHERE is_demo = 1")
        conn.execute("DELETE FROM moments WHERE is_demo = 1")
        c_del = conn.execute("DELETE FROM customers WHERE is_demo = 1").rowcount
    return {"success": True, "deleted_customers": c_del, "deleted_tasks": t_del}


def cmd_init(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        pass
    print(json.dumps({"success": True, "db": str(db_path)}, ensure_ascii=False))


def cmd_status(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        stats = {
            "db": str(db_path),
            "customers_total": conn.execute("SELECT COUNT(*) FROM customers WHERE role = 'customer'").fetchone()[0],
            "pending_triage_total": conn.execute("SELECT COUNT(*) FROM customers WHERE role IN ('pending', 'unknown')").fetchone()[0],
            "colleagues_total": conn.execute("SELECT COUNT(*) FROM customers WHERE role = 'colleague'").fetchone()[0],
            "ignored_total": conn.execute("SELECT COUNT(*) FROM customers WHERE role = 'ignored'").fetchone()[0],
            "messages_total": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            "messages_unarchived": conn.execute("SELECT COUNT(*) FROM messages JOIN customers USING(wxid) WHERE archived=0 AND role NOT IN ('colleague','ignored')").fetchone()[0],
            "voices_pending_transcript": conn.execute(
                "SELECT COUNT(*) FROM messages WHERE voice_transcribed = 0 AND voice_wav_path != ''"
            ).fetchone()[0],
            "moments_total": conn.execute("SELECT COUNT(*) FROM moments").fetchone()[0],
            "moments_unarchived": conn.execute("SELECT COUNT(*) FROM moments WHERE archived = 0").fetchone()[0],
            "open_followup_tasks": conn.execute("SELECT COUNT(*) FROM followup_tasks JOIN customers USING(wxid) WHERE status='待处理' AND role='customer'").fetchone()[0],
        }
        stats['workflow'] = workflow_summary(conn)
    print(json.dumps({'success': True, 'stats': stats}, ensure_ascii=False, indent=2))


def cmd_pending_voices(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT m.id, m.wxid, c.wx_remark, c.wx_nickname, m.time_text, m.direction, m.voice_wav_path
              FROM messages m
              LEFT JOIN customers c ON c.wxid = m.wxid
             WHERE m.voice_transcribed = 0 AND m.voice_wav_path != '' AND m.msg_type='voice'
               AND c.role NOT IN ('ignored','colleague') AND c.is_demo=0 AND m.is_demo=0
             ORDER BY m.create_time ASC
             LIMIT ?
            """,
            (args.limit,),
        ).fetchall()
    items = [dict(r) for r in rows]
    print(json.dumps({"success": True, "count": len(items), "voices": items}, ensure_ascii=False, indent=2))


def cmd_save_transcripts(args: argparse.Namespace) -> None:
    payload = read_json_input(args.file)
    items = payload.get("transcripts", payload) if isinstance(payload, dict) else payload
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        updated = 0
        with conn:
            for item in items:
                msg_id = int(item["id"])
                text = str(item.get("transcript") or "").strip()
                formatted = f"[语音转写] {text}" if text else "[语音消息·无法识别或空白]"
                cur = conn.execute(
                    """UPDATE messages SET content = ?, voice_transcribed = 1, archived=0
                       WHERE id = ? AND msg_type='voice' AND (voice_transcribed=0 OR content != ?)""",
                    (formatted, msg_id, formatted),
                )
                if cur.rowcount:
                    conn.execute('DELETE FROM archive_batches WHERE wxid=(SELECT wxid FROM messages WHERE id=?)', (msg_id,))
                updated += cur.rowcount
    print(json.dumps({"success": True, "updated": updated}, ensure_ascii=False))


def agent_profile(c):
    return {k: v for k, v in c.items() if v not in (None, '') and not k.startswith(('notion_', 'feishu_'))
            and k not in ('is_demo', 'created_at', 'updated_at')}


def cmd_pending_archive(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("DELETE FROM archive_batches WHERE created_at < datetime('now','localtime','-1 day')")
        if not 1 <= args.limit <= 15:
            raise ValueError('每次领取 1 至 15 名联系人')
        wxids_rows = conn.execute(
            """
            SELECT DISTINCT c.wxid FROM customers c JOIN (
                SELECT wxid FROM messages WHERE archived = 0 AND voice_transcribed=1 AND is_demo=0
                UNION
                SELECT wxid FROM moments WHERE archived = 0 AND is_demo=0
            ) p USING(wxid) WHERE c.is_demo=0 AND c.role NOT IN ('ignored','colleague')
            ORDER BY c.wxid LIMIT ?
            """,
            (args.limit,),
        ).fetchall()

        batches: list[dict[str, Any]] = []
        for r in wxids_rows:
            wxid = r["wxid"]
            cust = row_to_dict(conn.execute("SELECT * FROM customers WHERE wxid = ?", (wxid,)).fetchone())
            batch_id = uuid.uuid4().hex

            new_msgs = [
                dict(m)
                for m in conn.execute(
                    """
                    SELECT id, time_text, direction, msg_type, content, voice_wav_path, voice_transcribed, media_path
                      FROM messages
                     WHERE wxid = ? AND archived = 0 AND voice_transcribed=1 AND is_demo=0
                     ORDER BY create_time ASC, id ASC LIMIT 80
                    """,
                    (wxid,),
                ).fetchall()
            ]
            recent_history = [
                dict(m)
                for m in conn.execute(
                    """
                    SELECT time_text, direction, msg_type, content
                      FROM messages
                     WHERE wxid = ? AND archived = 1
                     ORDER BY create_time DESC, id DESC
                     LIMIT 8
                    """,
                    (wxid,),
                ).fetchall()
            ][::-1]
            new_moments = [
                dict(s)
                for s in conn.execute(
                    """
                    SELECT id, time_text, content, comments_json, media_json
                      FROM moments
                     WHERE wxid = ? AND archived = 0 AND is_demo=0
                     ORDER BY create_time ASC, id ASC LIMIT 10
                    """,
                    (wxid,),
                ).fetchall()
            ]
            conn.execute('INSERT INTO archive_batches VALUES(?,?,?,?,?,?)',
                         (batch_id, wxid, cust['revision'], json.dumps([m['id'] for m in new_msgs]),
                          json.dumps([m['id'] for m in new_moments]), now_iso()))
            batches.append(
                {
                    "batch_id": batch_id,
                    "wxid": wxid,
                    "existing_profile": agent_profile(cust),
                    "recent_history_context": recent_history,
                    "new_messages": new_msgs,
                    "new_moments": new_moments,
                }
            )
        conn.commit()
    print(json.dumps({"success": True, "count": len(batches), "contacts": batches}, ensure_ascii=False))


def cmd_apply_archive(args: argparse.Namespace) -> None:
    payload = read_json_input(args.file)
    profiles = payload.get("profiles", payload) if isinstance(payload, dict) else payload
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        ts = now_iso()
        upserted = 0
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            for p in profiles:
                wxid = str(p['wxid']).strip()
                existing = row_to_dict(conn.execute('SELECT * FROM customers WHERE wxid=?', (wxid,)).fetchone())
                batch = conn.execute('SELECT * FROM archive_batches WHERE wxid=? AND batch_id=?',
                                     (wxid, p.get('batch_id', ''))).fetchone()
                if not existing or not batch or existing['revision'] != batch['revision'] or existing['is_demo'] or existing['role'] in ('ignored','colleague'):
                    raise ValueError('无有效归档批次或资料已变更，请重新领取')
                locked = set(json.loads(existing['locked_fields']))
                locked.update(('last_contact_at','last_contact_ts','wx_remark','wx_nickname','next_followup_at','next_followup_label','ai_suggestion'))
                if existing['role'] == 'customer':
                    locked.add('role')
                if p.get('role',existing['role']) not in ('customer','colleague','ignored','pending','unknown'):
                    raise ValueError('未知联系人角色')
                if p.get('scheduled_test_drive_at'):
                    p['scheduled_test_drive_at'] = workflow.date_text(p['scheduled_test_drive_at'])
                updates: dict[str, Any] = {}
                for field in CUSTOMER_UPDATABLE_FIELDS:
                    if field not in locked and field in p and p[field] is not None:
                        val = p[field]
                        if isinstance(val, list):
                            val = "、".join(str(x) for x in val if x)
                        if val == "" and existing.get(field) and field not in ("scheduled_test_drive_at", "main_concerns"):
                            continue
                        updates[field] = val

                if not updates and not p.get('commitments') and p.get('reviewed_no_change') is not True:
                    raise ValueError('无画像更新时须显式确认 reviewed_no_change')
                if updates:
                    updates["notion_dirty"] = 1
                    updates["feishu_dirty"] = 1
                    updates["updated_at"] = ts
                    cols = ", ".join(f"{k} = ?" for k in updates.keys())
                    conn.execute(f"UPDATE customers SET {cols} WHERE wxid = ?", [*updates.values(), wxid])

                for kind in ('message', 'moment'):
                    offered = set(json.loads(batch[kind+'_ids']))
                    ids = set(p.get('archived_'+kind+'_ids', []))
                    if ids != offered:
                        raise ValueError('归档确认必须与本次领取的消息及动态 ID 完全一致')
                    for record_id in ids:
                        result = conn.execute(f'UPDATE {kind}s SET archived=1 WHERE wxid=? AND id=? AND archived=0', (wxid,record_id))
                        if result.rowcount != 1:
                            raise ValueError('批次已过期，请重新领取')
                if updates.get('role',existing['role']) == 'customer':
                    for item in p.get('commitments', []):
                        workflow.record_commitment(conn, wxid, item, json.loads(batch['message_ids']))
                conn.execute('DELETE FROM archive_batches WHERE wxid=?', (wxid,))
                refresh_contact_stats(conn, wxid)
                upserted += 1

    cloud_res = maybe_auto_cloud_push(db_path)
    print(json.dumps({"success": True, "upserted_profiles": upserted, "cloud_auto_push": cloud_res}, ensure_ascii=False))


def cmd_advisor_context(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        now_ts = int(dt.datetime.now().timestamp())
        active_cutoff = now_ts - int(args.active_days * 86400)
        stale_cutoff = now_ts - int(args.stale_days * 86400)

        tomorrow = (dt.date.today()+dt.timedelta(days=1)).isoformat()
        limit = max(1, min(15, args.limit))
        customers = conn.execute('''SELECT c.* FROM customers c WHERE c.role='customer' AND c.is_demo=0 AND c.wxid>?
            AND (c.scheduled_test_drive_at BETWEEN ? AND ?
              OR (c.next_followup_at != '' AND c.next_followup_at<=?)
              OR EXISTS (SELECT 1 FROM commitments k WHERE k.wxid=c.wxid AND k.status='待履行' AND substr(k.due_at,1,10)<=?)
              OR EXISTS (SELECT 1 FROM followup_tasks t WHERE t.wxid=c.wxid AND t.status='待处理' AND t.followup_date<=?)
              OR (c.sales_stage NOT IN ('已交付','暂缓或战败') AND
                 (c.last_contact_ts>=? OR c.awaiting_reply_status='我方待回'
                  OR (c.last_contact_ts BETWEEN 1 AND ? AND c.intent_level IN ('S','A','B')))))
            ORDER BY c.wxid LIMIT ?''', (args.after, today_str(), tomorrow, tomorrow, tomorrow, tomorrow,
                                         active_cutoff, stale_cutoff, limit+1)).fetchall()
        candidates: list[dict[str, Any]] = []
        for customer in customers[:limit]:
            c = dict(customer)
            wxid = c['wxid']

            open_tasks = [
                dict(t)
                for t in conn.execute(
                    """
                    SELECT id, source, task_key, is_locked, priority, suggested_action, followup_date, followup_time_label, status
                      FROM followup_tasks
                     WHERE wxid = ? AND status IN ('待处理', '暂缓')
                     ORDER BY followup_date ASC
                    """,
                    (wxid,),
                ).fetchall()
            ]
            recent_msgs = [
                dict(m)
                for m in conn.execute(
                    """
                    SELECT time_text, direction, msg_type, content
                      FROM messages
                     WHERE wxid = ?
                     ORDER BY create_time DESC, id DESC
                     LIMIT 12
                    """,
                    (wxid,),
                ).fetchall()
            ][::-1]
            recent_moments = [
                dict(s)
                for s in conn.execute(
                    """
                    SELECT time_text, content, comments_json
                      FROM moments
                     WHERE wxid = ?
                     ORDER BY create_time DESC, id DESC
                     LIMIT 5
                    """,
                    (wxid,),
                ).fetchall()
            ]
            days_since_contact = round((now_ts - c["last_contact_ts"]) / 86400, 1) if c["last_contact_ts"] > 0 else None
            candidates.append(
                {
                    "profile": agent_profile(c),
                    "commitments": get_commitments(conn, wxid),
                    "days_since_last_contact": days_since_contact,
                    "open_tasks": open_tasks,
                    "recent_messages": recent_msgs,
                    "recent_moments": recent_moments,
                }
            )

    print(
        json.dumps(
            {
                "success": True,
                "today": today_str(),
                "now": now_iso(),
                "candidate_count": len(candidates),
                "next_after": customers[limit-1]['wxid'] if len(customers)>limit else None,
                "candidates": candidates,
            },
            ensure_ascii=False,
        )
    )


def render_daily_briefing(conn: sqlite3.Connection, batch_date: str) -> pathlib.Path:
    report_dir = pathlib.Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent / 'reports'
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"{batch_date}_跟进简报.md"

    tasks = conn.execute(
        """
        SELECT t.*, c.wx_remark, c.intent_model, c.intent_level, c.sales_stage, c.awaiting_reply_status
          FROM followup_tasks t
          LEFT JOIN customers c ON c.wxid = t.wxid
         WHERE t.status='待处理' AND t.followup_date<=? AND c.role='customer' AND t.is_demo=0 AND c.is_demo=0
         ORDER BY
           CASE t.priority WHEN '🔴 高' THEN 0 WHEN '🟡 中' THEN 1 ELSE 2 END,
           t.followup_date ASC,
           t.id ASC
        """, (batch_date,)
    ).fetchall()
    tomorrow = (dt.date.fromisoformat(batch_date)+dt.timedelta(days=1)).isoformat()
    drives = conn.execute("""SELECT customer_name,scheduled_test_drive_at,intent_model FROM customers
        WHERE is_demo=0 AND role='customer' AND scheduled_test_drive_at BETWEEN ? AND ?
        ORDER BY scheduled_test_drive_at""", (batch_date, tomorrow)).fetchall()
    promises = [p for p in get_commitments(conn) if not p['is_demo'] and p['due_at'][:10]<=tomorrow]
    state = workflow_summary(conn)
    lines = [f'# 小米汽车客户每日跟进简报（{batch_date}）', '']
    if state['status'] != 'success':
        lines += ['> 本次数据尚未确认完整，请核对未处理消息和预约。' + state['detail'], '']
    lines += [f'**今日及逾期任务 {len(tasks)} 件 · 今明试驾 {len(drives)} 位 · 需核对承诺 {len(promises)} 件**', '']
    for row in drives:
        lines.append(f"- 试驾 · {row['scheduled_test_drive_at']} · {row['customer_name']} {row['intent_model']}")
    for p in promises:
        owner = '我方承诺' if p['owner']=='sales' else '客户承诺'
        lines.append(f"- {owner} · {p['due_at'] or '时间待确认'} · {p['customer_name']}：{p['content']}")
    lines += [
        '', '## 一、跟进任务清单',
        "",
        "| 客户 | 备注 | 车型/等级 | 优先级 | 建议行动 | 跟进时间 | 状态 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for t in tasks:
        model_tag = f"{t['intent_model'] or '待定'} ({t['intent_level'] or '-'})"
        time_disp = t['followup_date'] + (' · 已逾期' if t['followup_date'] < batch_date else ' ' + t['followup_time_label'])
        lines.append(
            f"| {t['customer_name']} | {t['wx_remark'] or '-'} | {model_tag} | {t['priority']} | "
            f"{t['suggested_action']} | {time_disp} | {t['status']} |"
        )

    lines.extend(["", "## 二、逐客行动依据与推荐微信话术", ""])
    for t in tasks:
        if t["status"] != "待处理":
            continue
        lines.append(f"### {t['priority']} {t['customer_name']}（{t['wx_remark'] or t['wxid']}）")
        lines.append(f"- **建议行动**：{t['suggested_action']}（计划日期：{t['followup_date']}）")
        if t["trigger_reason"]:
            lines.append(f"- **判断依据**：{t['trigger_reason']}")
        if t["suggested_script"]:
            lines.append(f"- **参考话术**：\n  > {t['suggested_script']}")
        lines.append("")

    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


def cmd_apply_advice(args: argparse.Namespace) -> None:
    payload = read_json_input(args.file)
    batch_date = workflow.date_text(payload.get('batch_date') or today_str())
    tasks = payload.get("tasks", [])
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        ts = now_iso()
        inserted = 0
        changed = set()
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            for item in tasks:
                wxid = str(item['wxid']).strip()
                cust = conn.execute("SELECT * FROM customers WHERE wxid=? AND role='customer' AND is_demo=0", (wxid,)).fetchone()
                if not cust or cust['sales_stage'] in ('已交付', '暂缓或战败'):
                    continue
                cname = cust['customer_name'] or cust['wx_remark'] or cust['wx_nickname'] or cust['customer_code']
                priority = str(item.get('priority') or '🟡 中').strip()
                action = str(item.get('suggested_action') or '').strip()
                f_date = workflow.date_text(item.get('followup_date') or batch_date)
                f_label = str(item.get('followup_time_label') or f_date).strip()
                status = str(item.get('status') or '待处理').strip()
                confidence = str(item.get('ai_confidence') or '低').strip()
                if not action or status not in ('待处理', '暂缓') or priority not in ('🔴 高','🟡 中','🟢 低') or confidence not in ('高','中','低'):
                    raise ValueError('建议缺少行动或状态、优先级、置信度不合法')
                key = str(item.get('task_key') or '').strip() or hashlib.sha256(action.encode()).hexdigest()[:24]
                # 同一事项原位更新；人工任务、完成记录及手动调整过的建议均不可被重建。
                result = conn.execute('''INSERT INTO followup_tasks (
                    wxid,customer_name,source,task_key,task_type,priority,suggested_action,
                    followup_date,followup_time_label,status,suggested_script,trigger_reason,batch_date,
                    advice_confidence,created_at,updated_at) VALUES(?,?,'ai',?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(wxid,source,task_key) WHERE task_key != '' DO UPDATE SET
                        customer_name=excluded.customer_name,priority=excluded.priority,suggested_action=excluded.suggested_action,
                        followup_date=excluded.followup_date,followup_time_label=excluded.followup_time_label,
                        status=excluded.status,suggested_script=excluded.suggested_script,trigger_reason=excluded.trigger_reason,
                        batch_date=excluded.batch_date,advice_confidence=excluded.advice_confidence,updated_at=excluded.updated_at
                    WHERE followup_tasks.is_locked=0 AND followup_tasks.status IN ('待处理','暂缓')''',
                    (wxid,cname,key,str(item.get('task_type') or '跟进'),priority,action,f_date,f_label,status,
                     str(item.get('suggested_script') or ''),str(item.get('trigger_reason') or ''),batch_date,confidence,ts,ts))
                if result.rowcount:
                    changed.add(wxid)
                    inserted += 1
            for wxid in changed:
                refresh_next_followup(conn, wxid)

        report_path = render_daily_briefing(conn, batch_date)
    cloud_res = maybe_auto_cloud_push(db_path)
    print(
        json.dumps(
            {
                "success": True,
                "tasks_written": inserted,
                "tasks_skipped": len(tasks)-inserted,
                "briefing_markdown": str(report_path),
                "cloud_auto_push": cloud_res,
            },
            ensure_ascii=False,
        )
    )


def cmd_workflow(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    conn = connect_db(db_path)
    output = {'success': True}
    try:
        if args.cmd == 'import-file':
            output.update(workflow.import_records(conn, pathlib.Path(args.file), refresh_contact_stats))
        elif args.cmd == 'run-start':
            output['backup'] = str(workflow.backup(db_path))
            output['run_id'] = workflow.begin_run(conn)
        elif args.cmd == 'run-finish':
            current = workflow_summary(conn)
            if current.get('run_id') != args.run_id or current['status'] != 'running':
                raise ValueError('当前无对应运行批次')
            cloud = maybe_auto_cloud_push(db_path, finishing=True) if args.status != 'failed' else {}
            snapshot = workflow.finish_run(conn, args.run_id, args.status, args.detail, cloud)
            report = render_daily_briefing(conn, today_str())
            path = report.with_name(today_str() + '_销售快照.json')
            path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
            output.update(success=snapshot['status']=='success', snapshot=snapshot, cloud=cloud, report=str(report))
        elif args.cmd == 'commitments':
            output['items'] = get_commitments(conn)
    finally:
        conn.close()
    print(json.dumps(output, ensure_ascii=False))
    if not output['success']:
        raise SystemExit(2)


def cmd_views(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    with closing(connect_db(db_path)) as conn:
        data = query_view(conn, args.view)
    print(json.dumps({"success": True, "view": args.view, "count": len(data), "items": data}, ensure_ascii=False, indent=2))


def cmd_seed_demo(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    print(json.dumps(seed_demo_data(db_path), ensure_ascii=False))


def cmd_clear_demo(args: argparse.Namespace) -> None:
    db_path = resolve_db_path(args.db)
    print(json.dumps(clear_demo_data(db_path), ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="小米汽车销售本地 CRM SQLite 管理工具")
    p.add_argument("--db", default=None, help="SQLite 数据库文件路径（默认 ~/.xiaomi-crm/crm.db）")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化 SQLite 表结构").set_defaults(func=cmd_init)
    sub.add_parser("status", help="查看数据库统计状态").set_defaults(func=cmd_status)
    sub.add_parser("seed-demo", help="灌入小米汽车销售演示样例数据").set_defaults(func=cmd_seed_demo)
    sub.add_parser("clear-demo", help="一键清理演示样例数据").set_defaults(func=cmd_clear_demo)

    for name in ('run-start','run-finish','import-file','commitments'):
        cmd = sub.add_parser(name)
        cmd.set_defaults(func=cmd_workflow)
        if name == 'run-finish':
            cmd.add_argument('--run-id', required=True)
            cmd.add_argument('--status', choices=['success','partial','failed'], required=True)
            cmd.add_argument('--detail', default='')
        elif name == 'import-file':
            cmd.add_argument('--file', required=True)

    s_pv = sub.add_parser("pending-voices", help="列出待转写为文字的 .wav 语音消息")
    s_pv.add_argument("--limit", type=int, default=100)
    s_pv.set_defaults(func=cmd_pending_voices)

    s_st = sub.add_parser("save-transcripts", help="批量写回语音转写文本")
    s_st.add_argument("--file", default="-", help="JSON 文件路径，或 - 从 stdin 读取")
    s_st.set_defaults(func=cmd_save_transcripts)

    s_pa = sub.add_parser("pending-archive", help="获取待归档联系人及其新增聊天/朋友圈")
    s_pa.add_argument("--limit", type=int, default=5)
    # 已排除联系人不得进入子代理输入。
    s_pa.set_defaults(func=cmd_pending_archive)

    s_aa = sub.add_parser("apply-archive", help="写入归档子代理产出的客户档案并标记消息已归档")
    s_aa.add_argument("--file", default="-")
    s_aa.set_defaults(func=cmd_apply_archive)

    s_ac = sub.add_parser("advisor-context", help="获取销售参谋子代理所需的活跃与待唤醒客户上下文")
    s_ac.add_argument("--active-days", type=float, default=3.0)
    s_ac.add_argument("--stale-days", type=float, default=7.0)
    s_ac.add_argument('--limit', type=int, default=8)
    s_ac.add_argument('--after', default='')
    s_ac.set_defaults(func=cmd_advisor_context)

    s_adv = sub.add_parser("apply-advice", help="写入销售参谋子代理产出的跟进任务并生成今日简报")
    s_adv.add_argument("--file", default="-")
    s_adv.set_defaults(func=cmd_apply_advice)

    s_views = sub.add_parser("views", help="按 Notion 7 大视图查询本地数据")
    s_views.add_argument(
        "--view",
        default="today",
        choices=[
            "today",
            "overdue",
            "high_intent",
            "stale_7d",
            "awaiting_customer",
            "upcoming_test_drive",
            "completed",
            "customers",
            "pending",
            "excluded",
            "colleagues",
            "all_tasks",
        ],
    )
    s_views.set_defaults(func=cmd_views)
    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except (KeyError, TypeError, ValueError, sqlite3.Error, OSError) as exc:
        print(json.dumps({'success': False, 'error': str(exc)}, ensure_ascii=False))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
