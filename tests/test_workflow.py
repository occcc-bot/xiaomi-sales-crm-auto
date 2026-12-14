"""Business regressions: synthetic data only, no external connections."""
import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/xiaomi-crm-daily/scripts'
sys.path.insert(0, str(SCRIPTS))
import crm_db as db


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'crm.db'
        self.c = db.connect_db(self.path)
        self.addCleanup(self.c.close)
        self.today = db.today_str()
        self.tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        self.c.execute("INSERT INTO customers(wxid,role,customer_name,created_at,updated_at,ai_confidence) VALUES ('a','customer','张先生',?,?,'低')", (self.today,self.today))
        self.c.commit()

    def cli(self, *args, payload=None):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), patch.object(sys,'stdin',io.StringIO(json.dumps(payload))):
            parsed = db.build_parser().parse_args(['--db',str(self.path), *args])
            parsed.func(parsed)
        return json.loads(stdout.getvalue())

    def add_msg(self, uid, voice=False):
        with self.c:
            return self.c.execute('''INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,voice_transcribed,created_at)
                                    VALUES('a',?,1,?,'me',?,?,?,?)''',
                                  (uid, self.today, 'voice' if voice else 'text', '明天给您报价', int(not voice),self.today)).lastrowid

    def take(self):
        row = self.cli('pending-archive')['contacts'][0]
        return dict(wxid='a', batch_id=row['batch_id'], reviewed_no_change=True, archived_message_ids=[m['id'] for m in row['new_messages']],
                    archived_moment_ids=[m['id'] for m in row['new_moments']])

    def test_confirmation_only_for_seen_ids(self):
        first = self.add_msg('1')
        voice = self.add_msg('2', True)
        profile = self.take()
        self.assertEqual(profile['archived_message_ids'], [first])
        late = self.add_msg('3')
        with self.assertRaises(ValueError):
            self.cli('apply-archive',payload={'profiles':[dict(profile, archived_message_ids=[])]})
        self.cli('apply-archive',payload={'profiles':[profile]})
        self.assertEqual(self.take()['archived_message_ids'], [late])
        self.cli('save-transcripts',payload=[{'id':voice,'transcript':'改期'}])
        self.assertEqual(self.take()['archived_message_ids'], [voice,late])
        self.cli('apply-archive',payload={'profiles':[self.take()]})
        self.cli('save-transcripts',payload=[{'id':voice,'transcript':'改期到下周'}])
        self.assertEqual(self.take()['archived_message_ids'], [voice])

    def test_commitment_verification_and_state(self):
        mid = self.add_msg('m')
        p = self.take()
        item = dict(owner='sales',message_id=mid,content='回复报价',due_at=self.tomorrow+' 14:30',evidence='明天给您报价')
        with self.assertRaises(ValueError):
            self.cli('apply-archive',payload={'profiles':[dict(p,commitments=[dict(item,owner='customer')])]})
        self.cli('apply-archive',payload={'profiles':[dict(p,commitments=[item])]})
        self.assertEqual(db.get_commitments(self.c)[0]['due_at'], self.tomorrow+' 14:30')
        self.assertEqual(self.c.execute('SELECT next_followup_at FROM customers').fetchone()[0],self.tomorrow)
        with self.c:
            self.c.execute("UPDATE followup_tasks SET status='已完成'")
        self.assertFalse(db.get_commitments(self.c))
        with self.c:
            self.assertTrue(db.set_commitment_status(self.c,1,'待履行'))
        self.assertEqual(self.c.execute('SELECT status FROM followup_tasks').fetchone()[0],'待处理')

    def test_manual_fields_and_repeated_advice(self):
        with self.c:
            self.c.execute("UPDATE customers SET budget_range='25万',locked_fields='[\"budget_range\"]'")
            db.sync_manual_followup(self.c,'a',self.today,'上午','置换')
        self.add_msg('m')
        self.cli('apply-archive',payload={'profiles':[dict(self.take(),budget_range='40万',role='ignored')]})
        tasks = [dict(wxid='a',suggested_action=label,replace_existing_open_tasks=True) for label in ['贷款','试驾']]
        tasks.append(dict(wxid='a',suggested_action='下月回访',status='暂缓'))
        self.cli('apply-advice',payload={'tasks':tasks})
        rows = [tuple(r) for r in self.c.execute('SELECT id,suggested_action FROM followup_tasks ORDER BY id')]
        self.assertEqual(len(rows),4)
        with self.c:
            self.c.execute("UPDATE followup_tasks SET status='已完成' WHERE id=2")
        self.cli('apply-advice',payload={'tasks':tasks})
        self.assertEqual(rows,[tuple(r) for r in self.c.execute('SELECT id,suggested_action FROM followup_tasks ORDER BY id')])
        self.assertEqual(self.c.execute('SELECT status FROM followup_tasks WHERE id=2').fetchone()[0],'已完成')
        self.assertEqual(tuple(self.c.execute('SELECT role,budget_range,ai_confidence FROM customers').fetchone()),('customer','25万','低'))

    def test_inactive_appointment_and_paging(self):
        with self.c:
            self.c.execute("UPDATE customers SET scheduled_test_drive_at=?,test_drive_status='已预约试驾'",(self.tomorrow,))
            for i in range(16):
                self.c.execute("INSERT INTO customers(wxid,role,next_followup_at,created_at,updated_at) VALUES (?,'customer',?,?,?)", (f'b{i}',self.today,self.today,self.today))
        db.seed_demo_data(self.path)
        seen = []
        after = ''
        while True:
            out = self.cli('advisor-context','--after',after)
            self.assertLessEqual(out['candidate_count'],8)
            seen.extend(row['profile']['wxid'] for row in out['candidates'])
            after = out['next_after']
            if not after:
                break
        self.assertEqual(len(set(seen)),17)
        self.assertIn('a',seen)
        self.assertFalse(any(k.startswith('demo_') for k in seen))

    def test_run_and_import(self):
        run = self.cli('run-start')
        self.assertTrue(Path(run['backup']).exists())
        with self.assertRaises(ValueError):
            self.cli('run-start')
        file = self.path.parent/'input.jsonl'
        file.write_text(json.dumps(dict(message_id='1',contact_id='a',sender='customer',timestamp=self.today+' 12:00:00',content='今天可以试驾吗？')),encoding='utf-8')
        with self.c:
            self.c.execute("UPDATE customers SET awaiting_reply_status='已收尾'")
        for expected in [1,0]:
            self.assertEqual(self.cli('import-file','--file',str(file))['inserted'],expected)
        self.assertEqual(self.c.execute('SELECT awaiting_reply_status FROM customers').fetchone()[0],'我方待回')
        with self.assertRaises(SystemExit):
            self.cli('run-finish','--run-id',run['run_id'],'--status','success')
        self.assertEqual(db.workflow_summary(self.c)['status'],'partial')
        self.cli('apply-archive',payload={'profiles':[self.take()]})
        out = self.cli('run-finish','--run-id',self.cli('run-start')['run_id'],'--status','success')
        self.assertEqual(out['snapshot']['status'],'success')
        self.assertTrue(Path(out['report']).is_file())

    @contextlib.contextmanager
    def assert_connections_closed(self):
        # Hold strong references, so a passing test never depends on destructor/GC timing.
        handles = []
        real_connect = sqlite3.connect

        def tracked(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            handles.append(conn)
            self.addCleanup(conn.close)
            return conn

        with patch.object(sqlite3, 'connect', side_effect=tracked):
            yield
        self.assertTrue(handles)
        for handle in handles:
            with self.assertRaises(sqlite3.ProgrammingError):
                handle.execute('SELECT 1')

    def test_rollback_closes_archive_and_advice(self):
        self.add_msg('persist')
        p = dict(self.take(), customer_name='不应提交', archived_message_ids=[])
        with self.assert_connections_closed():
            with self.assertRaises(ValueError):
                self.cli('apply-archive', payload={'profiles':[p]})
            with self.assertRaises(ValueError):
                self.cli('apply-advice', payload={'tasks':[{'wxid':'a','status':'未知'}]})
            with self.assertRaises(ValueError):
                self.cli('pending-archive', '--limit', '0')
        self.assertEqual(self.c.execute('SELECT customer_name FROM customers').fetchone()[0], '张先生')

    def test_duplicate_run_and_invalid_finish_close_handles(self):
        with self.assert_connections_closed():
            self.cli('run-start')
            with self.assertRaises(ValueError):
                self.cli('run-start')
            with self.assertRaises(ValueError):
                self.cli('run-finish', '--run-id', 'expired', '--status', 'failed')

    def test_failed_schema_open_closes_handle(self):
        with self.assert_connections_closed(), patch.object(db.workflow, 'migrate', side_effect=RuntimeError('migration')):
            with self.assertRaises(RuntimeError):
                db.connect_db(self.path.with_name('broken.db'))

    def test_backup_destination_failure_closes_source(self):
        with self.assert_connections_closed(), patch.object(db.workflow, 'uuid') as ids:
            ids.uuid4.return_value.hex = 'unavailable/folder'
            with self.assertRaises(sqlite3.OperationalError):
                db.workflow.backup(self.path)

    def test_legacy_migration_and_revision(self):
        path = self.path.with_name('old.db')
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA_SQL)
        old.execute("INSERT INTO customers(wxid,created_at,updated_at) VALUES('x','','')")
        old.commit()
        old.close()
        with contextlib.closing(db.connect_db(path)) as migrated:
            self.assertTrue(migrated.execute('SELECT customer_code FROM customers').fetchone()[0].startswith('XM-'))
            migrated.execute("UPDATE customers SET intent_model='SU7'")
            migrated.execute("UPDATE customers SET notion_dirty=0,notion_page_id='abc'")
            self.assertEqual(migrated.execute('SELECT revision FROM customers').fetchone()[0],2)

    def test_v2_to_v3_persona_trigger_and_long_term_stats(self):
        v2_path = self.path.with_name('v2_existing.db')
        v2_schema = '\n'.join(
            line for line in db.SCHEMA_SQL.splitlines()
            if 'social_relations' not in line and 'moments_profile' not in line
        )
        raw = sqlite3.connect(v2_path)
        raw.executescript(v2_schema)
        db.workflow.migrate(raw)
        raw.execute("INSERT INTO customers(wxid,customer_name,created_at,updated_at) VALUES('u1','测试先生','2026-12-01','2026-12-01')")
        raw.execute('PRAGMA user_version=2')
        raw.commit()
        raw.close()

        with contextlib.closing(db.connect_db(v2_path)) as migrated:
            self.assertEqual(migrated.execute('PRAGMA user_version').fetchone()[0], 3)
            with migrated:
                migrated.execute("UPDATE customers SET notion_dirty=0, feishu_dirty=0 WHERE wxid='u1'")
                migrated.execute("UPDATE customers SET social_relations='爱人共同决策', moments_profile='周末露营高频' WHERE wxid='u1'")
            rev, nd, fd = migrated.execute(
                "SELECT revision, notion_dirty, feishu_dirty FROM customers WHERE wxid='u1'"
            ).fetchone()
            self.assertEqual((rev, nd, fd), (2, 1, 1))

        with self.c:
            self.c.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,archived,created_at)
                VALUES ('a','lt1',1733059800,'2026-12-01 20:10:00','peer','text','晚上有空看方案',1,'2026-12-01'),
                       ('a','lt2',1733233200,'2026-12-03 20:20:00','peer','voice','[语音转写] 周末带家人看车',0,'2026-12-03')""")
            self.c.execute("""INSERT INTO moments(wxid,sns_uid,create_time,time_text,content,comments_json,archived,created_at)
                VALUES ('a','sns1',1733220000,'2026-12-03 16:40','湖边露营',?,0,'2026-12-03')""",
                (json.dumps({'location': '滴水湖', 'likes': ['家属A', '老车主B'],
                             'comments': [{'author': '家属A', 'text': '空间要大'}]}, ensure_ascii=False),))
        batch = self.cli('pending-archive')['contacts'][0]
        stats = batch['long_term_stats']
        self.assertEqual(stats['moments_total'], 1)
        self.assertEqual(stats['moments_likes_total'], 2)
        self.assertEqual(stats['top_moments_interactors'][0]['name'], '家属A')
        self.assertTrue(any('20:00' in h for h in stats['peak_hours']))
        self.cli('apply-archive', payload={'profiles': [{
            'wxid': 'a', 'batch_id': batch['batch_id'],
            'social_relations': '家属A共同拍板，老车主B推荐',
            'moments_profile': '常去滴水湖露营',
            'archived_message_ids': [m['id'] for m in batch['new_messages']],
            'archived_moment_ids': [m['id'] for m in batch['new_moments']],
        }]})
        saved = self.c.execute("SELECT social_relations, moments_profile FROM customers WHERE wxid='a'").fetchone()
        self.assertEqual(tuple(saved), ('家属A共同拍板，老车主B推荐', '常去滴水湖露营'))

    def test_weflow_bridge_moments_interaction_anonymization(self):
        import weflow_bridge as wb
        contacts_map = {
            'wxid_spouse': {'remark': '家属备注', 'nickname': '昵称A'},
            'wxid_owner': {'remark': '', 'nickname': '老车主昵称'},
        }
        likes = [
            {'from_username': 'wxid_spouse', 'from_nickname': ''},
            {'from_username': 'wxid_stranger_123', 'from_nickname': ''},
        ]
        comments = [
            {'from_username': 'wxid_owner', 'from_nickname': '', 'to_username': 'wxid_spouse', 'to_nickname': '',
             'text': '外放电露营很实用', 'create_time': 1733220600},
        ]
        encoded = wb._format_sns_interactions(likes, comments, '滴水湖', 'wxid_author', contacts_map)
        self.assertNotIn('wxid_', encoded)
        parsed = db.parse_moment_interactions(encoded)
        self.assertEqual(parsed['location'], '滴水湖')
        self.assertEqual(parsed['likes'], ['家属备注', '共同好友'])
        self.assertEqual(parsed['comments'][0]['author'], '老车主昵称')
        self.assertEqual(parsed['comments'][0]['reply_to'], '家属备注')

    def test_blank_voice_transcript_remains_recoverable(self):
        with self.c:
            vid = self.c.execute("""INSERT INTO messages(
                wxid,msg_uid,create_time,time_text,direction,msg_type,content,voice_wav_path,voice_transcribed,created_at)
                VALUES('a','v_blank',10,?,'peer','voice','','synthetic.wav',0,?)""", (self.today, self.today)).lastrowid
        self.cli('save-transcripts', payload=[{'id': vid, 'transcript': ''}])
        pending_ids = [v['id'] for v in self.cli('pending-voices')['voices']]
        self.assertEqual(pending_ids, [vid])
        self.cli('save-transcripts', payload=[{'id': vid, 'transcript': '（空白语音或环境音）'}])
        self.assertEqual(self.cli('pending-voices')['voices'], [])
        self.cli('apply-archive', payload={'profiles': [self.take()]})
        run = self.cli('run-start')
        out = self.cli('run-finish', '--run-id', run['run_id'], '--status', 'success')
        self.assertEqual(out['snapshot']['status'], 'success')

    def test_audit_regressions_advice_status_dirty_reply_lock_and_demo_sanity(self):
        self.cli('apply-advice', payload={'tasks': [{'wxid': 'a', 'task_key': 'trip:1', 'suggested_action': '出差后回访', 'status': '暂缓'}]})
        with self.c:
            self.c.execute("UPDATE followup_tasks SET status_dirty=0, notion_page_id='np1', notion_dirty=0 WHERE task_key='trip:1'")
        self.cli('apply-advice', payload={'tasks': [{'wxid': 'a', 'task_key': 'trip:1', 'suggested_action': '出差后回访', 'status': '待处理'}]})
        st, sdirty, ndirty = self.c.execute("SELECT status, status_dirty, notion_dirty FROM followup_tasks WHERE task_key='trip:1'").fetchone()
        self.assertEqual((st, sdirty, ndirty), ('待处理', 1, 1))

        with self.c:
            self.c.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,archived,created_at)
                VALUES('a','c3_m1',1733000000,'2026-12-01 10:00:00','peer','text','我下午顺路过来',0,'2026-12-01')""")
            self.c.execute("UPDATE customers SET last_contact_ts=1733000000, awaiting_reply_status='等待客户回复', locked_fields='[\"awaiting_reply_status\"]' WHERE wxid='a'")
        self.cli('apply-archive', payload={'profiles': [self.take()]})
        self.assertEqual(self.c.execute("SELECT awaiting_reply_status FROM customers WHERE wxid='a'").fetchone()[0], '等待客户回复')

        with self.c:
            self.c.execute("DELETE FROM messages WHERE wxid='a'")
            self.c.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,archived,created_at)
                VALUES ('a','d1',1733058000,'2026-12-01 21:00:00','peer','text','晚安',1,'2026-12-01'),
                       ('a','d2',1733101200,'2026-12-02 09:00:00','peer','text','早安',1,'2026-12-02')""")
            self.c.execute("""INSERT INTO moments(wxid,sns_uid,author_nickname,create_time,time_text,content,comments_json,archived,created_at)
                VALUES ('a','self_sns','客户原昵称',1733101200,'2026-12-02 09:05','晒车',?,1,'2026-12-02')""",
                (json.dumps({'comments': [{'author': '客户原昵称', 'text': '统一回复谢谢'}, {'author': '真实好友', 'text': '帅'}]}, ensure_ascii=False),))
        lt = db.compute_customer_long_term_stats(self.c, 'a')
        self.assertGreaterEqual(lt['span_days'], lt['active_days'])
        self.assertEqual([x['name'] for x in lt['top_moments_interactors']], ['真实好友'])

        demo_db = self.path.with_name('demo_sanity.db')
        db.seed_demo_data(demo_db)
        with contextlib.closing(db.connect_db(demo_db)) as dc:
            sat_str = dc.execute("SELECT scheduled_test_drive_at FROM customers WHERE wxid='demo_wxid_zhang'").fetchone()[0]
            mon_str = dc.execute("SELECT next_followup_at FROM customers WHERE wxid='demo_wxid_zhao'").fetchone()[0]
            self.assertEqual(dt.date.fromisoformat(sat_str).weekday(), 5)
            self.assertEqual(dt.date.fromisoformat(mon_str).weekday(), 0)
            now_ts = int(dt.datetime.now().timestamp()) + 60
            max_sns_ts = dc.execute("SELECT MAX(create_time) FROM moments WHERE is_demo=1").fetchone()[0]
            self.assertLessEqual(max_sns_ts, now_ts)
            for row in dc.execute("SELECT wxid, last_contact_at, awaiting_reply_status FROM customers WHERE role='customer' AND is_demo=1"):
                last_msg = dc.execute("SELECT time_text, direction FROM messages WHERE wxid=? ORDER BY create_time DESC, id DESC LIMIT 1", (row['wxid'],)).fetchone()
                self.assertEqual(row['last_contact_at'], last_msg['time_text'][:16], row['wxid'])
                if row['awaiting_reply_status'] != '已收尾':
                    expected_rep = '我方待回' if last_msg['direction'] == 'peer' else '等待客户回复'
                    self.assertEqual(row['awaiting_reply_status'], expected_rep, row['wxid'])


if __name__ == '__main__':
    unittest.main()
