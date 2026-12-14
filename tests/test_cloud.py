"""Offline cloud sync regression tests. Run: python -B -m unittest discover -s tests -p test_cloud.py"""
from __future__ import annotations

from copy import deepcopy
import json
import multiprocessing
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/xiaomi-crm-daily/scripts'))
import cloud_sync as cloud
import crm_db


WX = 'wxid_private_123'
CONFIG = {
    'notion_token': 'fake', 'notion_parent_page_id': 'parent',
    'notion_customers_db_id': 'customers', 'notion_tasks_db_id': 'tasks',
    'feishu_app_id': 'fake', 'feishu_app_secret': 'fake', 'feishu_app_token': 'fake',
    'feishu_customers_table_id': 'customers', 'feishu_tasks_table_id': 'tasks',
}


def _second_process(db, ready, requested, results):
    def fake(method, url, headers, body):
        requested.set()
        if url.endswith('/internal'):
            return {'code': 0, 'tenant_access_token': 'fake'}
        raise AssertionError('second process repeated a write')

    with patch.object(cloud, '_http_json', fake):
        ready.set()
        results.put(cloud.sync_feishu(db))


class CloudTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'test.db'
        self.conn = crm_db.connect_db(self.path)
        self.addCleanup(self.conn.close)
        crm_db.set_settings(self.conn, CONFIG)
        self.calls = []
        self.pages = []
        self.blocks = {}
        self.hook = None
        http = patch.object(cloud, '_http_json', self.http)
        http.start()
        self.addCleanup(http.stop)

    def http(self, method, url, headers, body=None):
        self.calls.append((method, url, body))
        if self.hook:
            result = self.hook(method, url, body)
            if result is not None:
                return result
        if url.endswith('/query'):
            if self.pages:
                return self.pages.pop(0)
            return {'results': [], 'has_more': False}
        if url.endswith('/internal'):
            return {'code': 0, 'tenant_access_token': 'fake'}
        if url.endswith('/tables'):
            return {'code': 0, 'data': {'table_id': f'table{len(self.calls)}'}}
        if '/records' in url:
            rid = url.rsplit('/', 1)[1] if method == 'PUT' else f'rec{len(self.calls)}'
            return {'code': 0, 'data': {'record': {'record_id': rid}}}
        if '/blocks/' in url:
            return self.block_http(method, url, body)
        if '/pages' in url or '/databases' in url:
            pid = url.rsplit('/', 1)[1] if method == 'PATCH' else f'page{len(self.calls)}'
            return {'id': pid, 'parent': {'type': 'database_id', 'database_id': 'customers'},
                    'last_edited_by': {'id': 'bot'}}
        raise AssertionError((method, url))

    def block_http(self, method, url, body):
        path = url.split('/blocks/')[1].split('?')[0]
        if path.endswith('/children'):
            pid = path.split('/')[0]
            if method == 'GET':
                children = [b for b in self.blocks.values() if b['parent'].get('page_id') == pid]
                return {'results': deepcopy(children), 'has_more': False}
            self.assertEqual(method, 'PATCH')
            self.assertEqual(len(body['children']), 1)
            bid = f'block{len(self.blocks)}'
            self.blocks[bid] = {**deepcopy(body['children'][0]), 'id': bid,
                                'parent': {'type': 'page_id', 'page_id': pid},
                                'created_by': {'id': 'bot'}, 'last_edited_by': {'id': 'bot'}}
            return {'results': [deepcopy(self.blocks[bid])], 'has_more': False}
        if method != 'GET':
            self.assertEqual(method, 'PATCH')
            self.assertEqual(set(body), {'paragraph'})
            self.blocks[path].update(deepcopy(body))
        return deepcopy(self.blocks[path])

    def block_writes(self):
        return [(m, url.split('/blocks/')[1]) for m, url, _ in self.calls if '/blocks/' in url and m != 'GET']

    def execute(self, sql, args=()):
        with self.conn:
            return self.conn.execute(sql, args)

    def customer(self, wxid=WX, role='customer', demo=0):
        self.execute("""INSERT INTO customers(wxid, role, is_demo, customer_name, wx_remark, profile_notes,
                         persona_tags, social_relations, moments_profile, persona_summary, moments_insights, created_at, updated_at)
                         VALUES (?,?,?,?,?,'private-notes','private-tag','private-social','private-mprofile','private-persona','private-insight','t','t')""",
                     (wxid, role, demo, wxid, f'备注 {wxid}'))
        return self.conn.execute('SELECT customer_code FROM customers WHERE wxid=?', (wxid,)).fetchone()[0]

    def task(self, pid='', wxid=WX, status='待处理', changed=0, demo=0):
        return self.execute("""INSERT INTO followup_tasks(wxid, customer_name, suggested_action, suggested_script,
                             followup_date, trigger_reason, status, status_dirty, is_demo, notion_page_id,
                             created_at, updated_at) VALUES (?,?,?,?,'2025-01-01','private-evidence',?,?,?,?, 't','t')""",
                            (wxid, wxid, f'联系 {wxid}', '推荐话术', status, changed, demo, pid)).lastrowid

    def raw(self):
        for demo in (0, 1):
            self.execute("""INSERT INTO messages(wxid, msg_uid, create_time, time_text, direction, msg_type,
                          content, is_demo, created_at) VALUES (?,?,1,'t','peer','text',?,?,'t')""",
                         (WX, demo, 'demo-chat' if demo else f'private-chat {WX}', demo))
            self.execute("""INSERT INTO moments(wxid, sns_uid, create_time, time_text, content, is_demo, created_at)
                          VALUES (?,?,1,'t',?,?,'t')""", (WX, demo, 'demo-post' if demo else 'private-post', demo))

    def synced(self, result, customers, tasks):
        self.assertIs(result['success'], True, result)
        self.assertEqual(result['errors'], [])
        self.assertEqual((result['pushed_customers'], result['pushed_tasks']), (customers, tasks))

    def failed(self, result):
        self.assertIs(result['success'], False, result)
        self.assertTrue(result['errors'])

    def test_dates(self):
        for val, expected in [('1970-01-01', -28800000), ('1970-01-01 08:00', 0),
                              ('1970-01-01 08:00:01', 1000), ('1970-01-01T08:00:01.250+08:00', 1250),
                              ('1970-01-01T00:00:01Z', 1000), ('2025-02-29', None), ('', None)]:
            self.assertEqual(cloud._date_to_ms(val), expected, val)
        self.customer()
        self.task()
        self.execute("UPDATE customers SET last_contact_at='1970-01-01 08:00:02', scheduled_test_drive_at='1970-01-01'")
        self.synced(cloud.sync_feishu(self.path), 1, 1)
        customer, task = [b['fields'] for _, _, b in self.calls if 'fields' in b]
        self.assertEqual(customer['最后联系'], 2000)
        self.assertEqual(customer['预约试驾日期'], -28800000)
        self.assertEqual(task['跟进日期'], 1735660800000)
        self.execute("UPDATE customers SET last_contact_at='invalid'")
        self.failed(cloud.sync_feishu(self.path))
        self.assertEqual(self.conn.execute('SELECT feishu_dirty FROM customers').fetchone()[0], 1)

    def test_private_defaults_and_existing_pages(self):
        code = self.customer()
        self.task()
        self.raw()
        self.synced(cloud.sync_notion(self.path), 1, 1)
        self.synced(cloud.sync_feishu(self.path), 1, 1)
        payloads = json.dumps(self.calls, ensure_ascii=False)
        for secret in (WX, 'private-', 'demo-chat', 'demo-post', '画像标签', '画像纪要'):
            self.assertNotIn(secret, payloads)
        self.assertEqual(self.calls[1][2]['properties']['wxid']['rich_text'][0]['text']['content'], code)
        self.assertEqual(self.calls[4][2]['fields']['wxid'], code)
        self.assertEqual(self.calls[5][2]['fields']['客户'], code)
        self.assertFalse(any('/blocks' in url for _, url, _ in self.calls))
        self.assertNotIn('children', self.calls[1][2])
        self.calls.clear()
        self.synced(cloud.sync_notion(self.path, force_all=True), 1, 1)
        self.assertFalse(any('/blocks' in url or method == 'DELETE' for method, url, _ in self.calls))
        writes = [(m, set(b)) for m, url, b in self.calls if '/pages' in url]
        self.assertEqual(writes, [('PATCH', {'properties'})] * 2)
        self.assertNotIn('状态', self.calls[-1][2]['properties'])
        self.assertNotIn('private-', json.dumps(self.calls))

    def test_opt_ins_are_independent_and_raw_is_notion_only(self):
        self.customer()
        self.task()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1', 'cloud_include_persona': 'true'})
        self.synced(cloud.sync_notion(self.path), 1, 1)
        text = json.dumps(self.calls)
        for allowed in ('private-post', 'private-chat', 'private-evidence'):
            self.assertIn(allowed, text)
        for secret in ('demo-chat', 'demo-post', WX, 'private-tag', 'private-insight', 'private-notes'):
            self.assertNotIn(secret, text)
        self.calls.clear()
        crm_db.set_settings(self.conn, {'cloud_include_persona': '1', 'cloud_include_wxid': '1'})
        self.synced(cloud.sync_feishu(self.path), 1, 1)
        text = json.dumps(self.calls)
        for allowed in (WX, 'private-tag', 'private-social', 'private-mprofile', 'private-insight', 'private-notes'):
            self.assertIn(allowed, text)
        for secret in ('private-chat', 'private-post', 'private-evidence'):
            self.assertNotIn(secret, text)

    def test_clean_legacy_page_gets_one_managed_block_and_incremental_refresh(self):
        code = self.customer()
        self.raw()
        self.execute("UPDATE customers SET notion_page_id='old', notion_dirty=0")
        self.execute("UPDATE moments SET content=content||' wxid_other_person'")
        for bid, title in [('manual', '🔄 CRM 自动更新 · 仿写'), ('legacy', '💬 最近微信沟通实录')]:
            self.blocks[bid] = {'id': bid, 'type': 'paragraph', 'parent': {'type': 'page_id', 'page_id': 'old'},
                                'paragraph': {'rich_text': [{'text': {'content': title}}]}}
        original = deepcopy(self.blocks)
        crm_db.set_settings(self.conn, {'cloud_include_persona': '1', 'cloud_include_raw': '1'})
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [('PATCH', 'old/children')])
        state = self.conn.execute('SELECT page_id,block_id,customer_code FROM notion_customer_blocks').fetchone()
        self.assertEqual(tuple(state), ('old', 'block2', code))
        text = json.dumps(self.blocks['block2'])
        for value in ('private-chat', 'private-post', 'private-persona', 'private-insight', code):
            self.assertIn(value, text)
        for value in (WX, 'wxid_other_person', 'demo-chat', 'demo-post'):
            self.assertNotIn(value, text)
        self.calls.clear()
        self.synced(cloud.sync_notion(self.path), 0, 0)
        self.assertFalse(any('/blocks/' in url or '/pages' in url for _, url, _ in self.calls))
        # 不依赖客户 dirty：仅原文变化也会触发，超长消息不会挤掉后面的消息。
        self.execute("UPDATE messages SET content=? WHERE is_demo=0", ('🙂' * 3000,))
        self.execute("UPDATE moments SET content='new-post' WHERE is_demo=0")
        self.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,created_at)
                        VALUES (?, 'next', 2, 't', 'me', 'text', 'new-chat', 't')""", (WX,))
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [('PATCH', 'block2')])
        rich = self.blocks['block2']['paragraph']['rich_text']
        self.assertTrue(all(len(r['text']['content'].encode('utf-16-le')) <= 4000 for r in rich))
        self.assertIn('new-post', json.dumps(rich))
        self.assertIn('new-chat', json.dumps(rich))
        self.calls.clear()
        self.execute("UPDATE customers SET persona_summary='new-persona'")
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [('PATCH', 'block2')])
        self.assertIn('new-persona', json.dumps(self.blocks['block2']))
        self.assertEqual({k: self.blocks[k] for k in original}, original)
        self.assertEqual(len(self.blocks), 3)

    def test_new_page_reuses_block_across_independent_opt_ins_and_revocation(self):
        self.customer()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_persona': '1'})
        self.synced(cloud.sync_notion(self.path), 1, 0)
        pid = self.conn.execute('SELECT notion_page_id FROM customers').fetchone()[0]
        self.assertEqual(self.block_writes(), [('PATCH', pid + '/children')])
        self.assertNotIn('children', next(b for _, url, b in self.calls if url.endswith('/pages')))
        self.assertIn('private-persona', json.dumps(self.blocks))
        for secret in (WX, 'private-chat', 'private-post'):
            self.assertNotIn(secret, json.dumps(self.calls))
        self.calls.clear()
        crm_db.set_settings(self.conn, {'cloud_include_persona': '0', 'cloud_include_raw': '1'})
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [('PATCH', 'block0')])
        for secret in (WX, 'private-tag', 'private-persona', 'private-insight', 'private-notes'):
            self.assertNotIn(secret, json.dumps(self.calls))
        self.assertIn('private-chat', json.dumps(self.blocks))
        self.calls.clear()
        crm_db.set_settings(self.conn, {'cloud_include_persona': '1', 'cloud_include_raw': '0'})
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [('PATCH', 'block0')])
        self.assertNotIn('private-chat', json.dumps(self.calls))
        self.assertNotIn('private-post', json.dumps(self.calls))
        self.calls.clear()
        crm_db.set_settings(self.conn, {'cloud_include_persona': '0'})
        self.execute("UPDATE customers SET persona_summary='private-revoked'")
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertFalse(any('/blocks/' in url for _, url, _ in self.calls))
        self.assertNotIn('private-', json.dumps(self.calls))
        self.assertEqual(len(self.blocks), 1)

    def test_failed_append_keeps_page_and_patch_retry_keeps_block(self):
        self.customer()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})

        def timeout(method, url, body):
            if method == 'PATCH' and '/blocks/' in url:
                raise TimeoutError('mock timeout')
        self.hook = timeout
        self.failed(cloud.sync_notion(self.path))
        pid, dirty = self.conn.execute('SELECT notion_page_id, notion_dirty FROM customers').fetchone()
        self.assertTrue(pid)
        self.assertEqual(dirty, 1)
        self.assertNotIn('notion_last_sync_at', crm_db.get_settings(self.conn))
        self.calls.clear()
        self.hook = None
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [('PATCH', pid + '/children')])
        self.assertFalse(any(url.endswith('/pages') for _, url, _ in self.calls))
        self.execute("UPDATE moments SET content='only-raw-change'")
        self.hook = timeout
        self.failed(cloud.sync_notion(self.path))
        self.assertEqual(self.conn.execute('SELECT notion_dirty FROM customers').fetchone()[0], 1)
        self.calls.clear()
        self.hook = None
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [('PATCH', 'block0')])
        self.assertIn('only-raw-change', json.dumps(self.blocks))
        self.assertEqual(len(self.blocks), 1)

    def test_lost_block_receipts_recover_without_duplicate_or_resending_revoked_data(self):
        self.customer()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})

        def lost(method, url, body):
            if method == 'PATCH' and '/blocks/' in url:
                self.block_http(method, url, body)
                raise TimeoutError('lost acknowledgement')
        self.hook = lost
        self.failed(cloud.sync_notion(self.path))
        self.assertEqual(len(self.blocks), 1)
        self.calls.clear()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '0', 'cloud_include_persona': '1'})

        def paged(method, url, body):
            if '/children?' in url and 'start_cursor=' not in url:
                return {'results': [{'type': 'quote', 'id': 'manual'}], 'has_more': True, 'next_cursor': 'next'}
            return lost(method, url, body)
        self.hook = paged
        self.failed(cloud.sync_notion(self.path))
        self.assertTrue(any('start_cursor=next' in url for _, url, _ in self.calls))
        self.assertEqual(self.block_writes(), [('PATCH', 'block0')])
        self.assertNotIn('private-chat', json.dumps(self.calls))
        self.calls.clear()
        self.hook = None
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes(), [])
        self.assertEqual(len(self.blocks), 1)
        self.assertIn('private-persona', json.dumps(self.blocks))
        self.assertNotIn('private-chat', json.dumps(self.blocks))

    def test_moved_edited_or_unverifiable_blocks_are_never_replaced(self):
        self.customer()
        crm_db.set_settings(self.conn, {'cloud_include_persona': '1'})
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.execute("UPDATE customers SET persona_summary='replacement'")
        original = deepcopy(self.blocks['block0'])
        for change in ({'parent': {'type': 'page_id', 'page_id': 'other'}}, {'id': 'manual'},
                       {'archived': True}, {'last_edited_by': {'id': 'human'}}, {'created_by': {'id': 'human'}},
                       {'paragraph': {'rich_text': [{'text': {'content': 'manual'}}]}}, {}):
            with self.subTest(change=change):
                self.blocks['block0'] = {**deepcopy(original), **change}
                if not change:
                    self.blocks['block0']['paragraph']['rich_text'][0]['text']['content'] += 'manual edit'
                self.calls.clear()
                self.failed(cloud.sync_notion(self.path))
                self.assertEqual(self.block_writes(), [])
                self.assertEqual(self.conn.execute('SELECT notion_dirty FROM customers').fetchone()[0], 1)
        self.blocks['block0'] = original
        self.execute("UPDATE notion_customer_blocks SET customer_code='other'")
        self.failed(cloud.sync_notion(self.path))
        self.assertEqual(self.block_writes(), [])

    def test_new_page_and_block_receipts_survive_inflight_changes(self):
        self.customer()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})

        def revoke(method, url, body):
            if url.endswith('/pages'):
                crm_db.set_settings(self.conn, {'cloud_include_raw': '0'})
        self.hook = revoke
        self.failed(cloud.sync_notion(self.path))
        pid, dirty = self.conn.execute('SELECT notion_page_id, notion_dirty FROM customers').fetchone()
        self.assertTrue(pid)
        self.assertEqual(dirty, 1)
        self.assertEqual(self.block_writes(), [])
        self.assertNotIn('private-chat', json.dumps(self.calls))
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})

        def edit(method, url, body):
            if url.endswith('/children'):
                self.execute("UPDATE messages SET content='newer-text'")
        self.hook = edit
        self.failed(cloud.sync_notion(self.path))
        self.assertEqual(self.block_writes(), [('PATCH', pid + '/children')])
        self.assertEqual(self.conn.execute('SELECT notion_dirty FROM customers').fetchone()[0], 1)
        self.hook = None
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.assertEqual(self.block_writes()[-1], ('PATCH', 'block0'))
        self.assertIn('newer-text', json.dumps(self.blocks))
        self.assertEqual(sum(url.endswith('/pages') for _, url, _ in self.calls), 1)
        self.assertEqual(len(self.blocks), 1)

    def test_wrong_database_or_shared_customer_page_cannot_receive_body(self):
        self.customer()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})
        self.execute("UPDATE customers SET notion_page_id='old'")

        def wrong_parent(method, url, body):
            if url.endswith('/pages/old'):
                return {'id': 'old', 'last_edited_by': {'id': 'bot'},
                        'parent': {'type': 'database_id', 'database_id': 'other'}}
        self.hook = wrong_parent
        self.failed(cloud.sync_notion(self.path))
        self.assertEqual(self.block_writes(), [])
        self.hook = None
        self.calls.clear()
        self.customer('second')
        self.execute("UPDATE customers SET notion_page_id='old'")
        self.failed(cloud.sync_notion(self.path))
        self.assertTrue(all(url.endswith('/query') for _, url, _ in self.calls))
        self.assertEqual(self.conn.execute('SELECT sum(notion_dirty) FROM customers').fetchone()[0], 2)

    def test_body_rechecks_privacy_role_revision_and_raw_snapshot(self):
        self.customer()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.execute("UPDATE messages SET content='unsent'")
        for sql in ("UPDATE customers SET customer_name='different'", "UPDATE moments SET content='changed'",
                    "UPDATE app_settings SET value='0' WHERE key='cloud_include_raw'", "UPDATE customers SET role='ignored'"):
            with self.subTest(sql=sql):
                def race(method, url, body):
                    if method == 'GET' and url.endswith('/block0'):
                        self.execute(sql)
                self.hook = race
                self.calls.clear()
                self.failed(cloud.sync_notion(self.path))
                self.assertEqual(self.block_writes(), [])
                self.assertNotIn('unsent', json.dumps(self.calls))
                self.assertEqual(self.conn.execute('SELECT notion_dirty FROM customers').fetchone()[0], 1)
                crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})
        self.synced(cloud.sync_notion(self.path, force_all=True), 0, 0)

    def test_excluded_and_demo_survive_rebinding_and_force(self):
        for i, role in enumerate(('pending', 'colleague', 'ignored', 'unknown', 'customer')):
            wxid = f'private-skip-{i}'
            self.customer(wxid, role, demo=int(role == 'customer'))
            self.task(f'old-{i}', wxid)
        self.customer()
        self.task('old-demo', demo=1)
        self.execute("UPDATE followup_tasks SET feishu_record_id='keep'")
        cloud.init_notion_databases(self.path)
        options = self.calls[-1][2]['properties']['状态']['select']['options']
        self.assertIn('已取消', [o['name'] for o in options])
        cloud.init_feishu_tables(self.path)
        fields = self.calls[-1][2]['table']['fields']
        options = next(f for f in fields if f['field_name'] == '状态')['property']['options']
        self.assertIn('已取消', [o['name'] for o in options])
        self.pages = [{'results': [{'id': 'old-2'}, {'id': 'old-demo'}], 'has_more': False}]
        self.synced(cloud.sync_notion(self.path, force_all=True), 1, 0)
        self.synced(cloud.sync_feishu(self.path, force_all=True), 1, 0)
        count = self.conn.execute("""SELECT count(*) FROM followup_tasks WHERE notion_page_id LIKE 'old-%'
                                 AND feishu_record_id='keep' AND status='待处理'""").fetchone()[0]
        self.assertEqual(count, 6)

    def test_role_rechecked_while_queued_and_before_send(self):
        self.customer()
        self.customer('zz_later')
        self.task(wxid='zz_later')

        def exclude(method, url, body):
            if '/pages' in url:
                self.execute("UPDATE customers SET role='ignored' WHERE wxid='zz_later'")
        self.hook = exclude
        self.synced(cloud.sync_notion(self.path), 1, 0)
        self.calls.clear()
        self.hook = None
        original = cloud._customer_to_feishu_fields

        def change_role(data):
            self.execute("UPDATE customers SET role='colleague'")
            return original(data)
        with patch.object(cloud, '_customer_to_feishu_fields', change_role):
            self.failed(cloud.sync_feishu(self.path))
        self.assertFalse(any('/records' in url for _, url, _ in self.calls))

    def test_exclusion_in_flight_keeps_ids_and_stops_next_task(self):
        self.customer()
        self.task('first', changed=1)
        self.task('second', changed=1)

        def exclude(method, url, body):
            if url.endswith('/first'):
                self.execute("UPDATE customers SET role='ignored'")
        self.hook = exclude
        result = cloud.sync_notion(self.path)
        self.failed(result)
        self.assertEqual(result['pushed_tasks'], 0)
        self.assertFalse(any(url.endswith('/second') for _, url, _ in self.calls))
        rows = self.conn.execute('SELECT notion_page_id, notion_dirty, status_dirty FROM followup_tasks ORDER BY id')
        self.assertEqual(list(map(tuple, rows)), [('first', 1, 1), ('second', 1, 1)])
        self.synced(cloud.sync_notion(self.path, force_all=True), 0, 0)

    def test_privacy_revoked_before_send(self):
        self.customer()
        self.raw()
        crm_db.set_settings(self.conn, {'cloud_include_raw': '1'})

        def revoke(method, url, body):
            if url.endswith('/query'):
                crm_db.set_settings(self.conn, {'cloud_include_raw': '0'})
        self.hook = revoke
        self.failed(cloud.sync_notion(self.path))
        self.assertTrue(all(url.endswith('/query') for _, url, _ in self.calls))
        self.assertEqual(self.conn.execute('SELECT notion_dirty FROM customers').fetchone()[0], 1)

    def test_paginated_pull_preserves_content_dirty_and_refreshes_once(self):
        self.customer()
        for page in ('first', 'second', 'next'):
            self.task(page)
        self.execute('UPDATE followup_tasks SET notion_dirty=0, feishu_dirty=0')
        self.execute("UPDATE followup_tasks SET suggested_script='新内容' WHERE notion_page_id='second'")
        self.pages = [{'results': [{'id': 'first'}], 'has_more': True, 'next_cursor': 'more'},
                      {'results': [{'id': 'second'}, {'id': 'first'}], 'has_more': False}]
        with patch.object(crm_db, 'refresh_next_followup', wraps=crm_db.refresh_next_followup) as refresh:
            result = cloud.sync_notion(self.path)
            refresh.assert_called_once()
        self.synced(result, 1, 1)
        self.assertEqual(result['pulled_completed_tasks'], 2)
        self.assertEqual(self.calls[1][2]['start_cursor'], 'more')
        self.assertTrue(self.calls[-1][1].endswith('/second'))
        self.assertIn('新内容', json.dumps(self.calls[-1][2], ensure_ascii=False))
        rows = self.conn.execute('SELECT status, feishu_dirty, notion_dirty, status_dirty FROM followup_tasks ORDER BY id')
        self.assertEqual(list(map(tuple, rows)), [('已完成', 1, 0, 0)] * 2 + [('待处理', 0, 0, 0)])
        self.assertEqual(self.conn.execute('SELECT next_followup_at FROM customers').fetchone()[0], '2025-01-01')

    def test_reopen_pause_cancel_are_local_until_notion_ack(self):
        self.customer()
        statuses = ('待处理', '暂缓', '已取消')
        for i, status in enumerate(statuses):
            self.task(f't{i}', status=status, changed=1)
        self.execute("UPDATE followup_tasks SET feishu_record_id=notion_page_id, notion_dirty=0")
        self.synced(cloud.sync_feishu(self.path), 1, 3)
        self.assertEqual([b['fields']['状态'] for m, _, b in self.calls if m == 'PUT'], list(statuses))
        self.assertEqual(self.conn.execute('SELECT sum(status_dirty) FROM followup_tasks').fetchone()[0], 3)
        self.pages = [{'results': [{'id': f't{i}'} for i in range(3)], 'has_more': False}]
        result = cloud.sync_notion(self.path)
        self.synced(result, 1, 3)
        self.assertEqual(result['pulled_completed_tasks'], 0)
        self.assertEqual([b['properties']['状态']['select']['name'] for m, _, b in self.calls if m == 'PATCH'], list(statuses))
        self.assertEqual(self.conn.execute('SELECT sum(status_dirty) FROM followup_tasks').fetchone()[0], 0)

    def test_conflict_during_pull_defers_write(self):
        self.customer()
        self.task('p')
        self.pages = [{'results': [{'id': 'p'}], 'has_more': False}]

        def edit(method, url, body):
            if url.endswith('/query'):
                self.execute("UPDATE followup_tasks SET status='暂缓', status_dirty=1")
        self.hook = edit
        result = cloud.sync_notion(self.path, True)
        self.failed(result)
        self.assertEqual((result['pulled_completed_tasks'], result['pushed_tasks']), (0, 0))
        t = self.conn.execute('SELECT status,status_dirty,notion_dirty FROM followup_tasks').fetchone()
        self.assertEqual(tuple(t), ('暂缓', 1, 1))

    def test_pull_refuses_wrong_task_and_rolls_back_failed_refresh(self):
        self.customer()
        self.task('linked')
        self.pages = [{'results': [{'id': 'linked', 'properties': {'本地任务ID': {'number': 999}}}],
                       'has_more': False}]
        self.failed(cloud.sync_notion(self.path))
        self.pages = [{'results': [{'id': 'linked'}], 'has_more': False}]
        with patch.object(crm_db, 'refresh_next_followup', side_effect=RuntimeError('refresh failed')):
            result = cloud.sync_notion(self.path)
        self.failed(result)
        self.assertIn('refresh failed', result['errors'][0])
        self.assertEqual(self.conn.execute('SELECT status FROM followup_tasks').fetchone()[0], '待处理')
        self.assertTrue(all(url.endswith('/query') for _, url, _ in self.calls))

    def test_incomplete_pull_is_not_applied(self):
        self.customer()
        self.task('p')
        for broken in ({}, {'results': [], 'has_more': True},
                       {'results': [], 'has_more': True, 'next_cursor': 'loop'}):
            self.pages = [{'results': [{'id': 'p'}], 'has_more': True, 'next_cursor': 'loop'}, broken]
            self.failed(cloud.sync_notion(self.path))
        self.assertTrue(all(url.endswith('/query') for _, url, _ in self.calls))
        self.assertEqual(self.conn.execute('SELECT status FROM followup_tasks').fetchone()[0], '待处理')
        self.assertNotIn('notion_last_sync_at', crm_db.get_settings(self.conn))

    def test_revisions_not_timestamps_guard_create_receipts(self):
        self.customer()
        self.task(changed=1)

        def race(method, url, body):
            if '/pages' in url or '/records' in url:
                if '本地任务ID' in body.get('properties', body.get('fields', {})):
                    self.execute("UPDATE followup_tasks SET suggested_action=suggested_action||'!'")
                else:
                    self.execute("UPDATE customers SET customer_name=customer_name||'!'")
        for sync, channel, remote in [(cloud.sync_notion, 'notion', 'notion_page_id'),
                                      (cloud.sync_feishu, 'feishu', 'feishu_record_id')]:
            self.hook = race
            result = sync(self.path)
            self.failed(result)
            self.assertEqual((result['pushed_tasks'], result['pushed_customers']), (0, 0))
            self.assertNotIn(channel + '_last_sync_at', crm_db.get_settings(self.conn))
            for table in ('customers', 'followup_tasks'):
                row = self.conn.execute(f'SELECT {remote}, {channel}_dirty, updated_at FROM {table}').fetchone()
                self.assertTrue(row[0])
                self.assertEqual(tuple(row)[1:], (1, 't'))
            if channel == 'notion':
                self.assertEqual(self.conn.execute('SELECT status_dirty FROM followup_tasks').fetchone()[0], 1)
            self.hook = None
            self.calls.clear()
            self.synced(sync(self.path), 1, 1)
            self.assertEqual([m for m, url, _ in self.calls if '/pages' in url or '/records' in url],
                             ['PATCH' if channel == 'notion' else 'PUT'] * 2)
            self.synced(sync(self.path), 0, 0)

    def test_partial_failure_and_bad_ack(self):
        self.customer()
        self.task('pending', changed=1)

        def fail(method, url, body):
            if url.endswith('/pending'):
                raise TimeoutError('mock failure')
            if '/tasks/records' in url:
                return {'code': 0, 'data': {'record': {'record_id': ''}}}
        self.hook = fail
        for channel, sync in [('notion', cloud.sync_notion), ('feishu', cloud.sync_feishu)]:
            result = sync(self.path)
            self.failed(result)
            self.assertEqual((result['pushed_customers'], result['pushed_tasks']), (1, 0))
            self.assertNotIn(channel + '_last_sync_at', crm_db.get_settings(self.conn))
        row = self.conn.execute('SELECT status_dirty, notion_dirty, feishu_dirty FROM followup_tasks').fetchone()
        self.assertEqual(tuple(row), (1, 1, 1))
        self.hook = lambda *args: {'code': 401, 'msg': 'auth failed'}
        self.failed(cloud.sync_feishu(self.path))

    def test_cross_process_serialization(self):
        self.customer()
        ctx = multiprocessing.get_context('spawn')
        ready, requested, results = ctx.Event(), ctx.Event(), ctx.Queue()
        self.addCleanup(results.join_thread)
        self.addCleanup(results.close)
        proc = ctx.Process(target=_second_process, args=(self.path, ready, requested, results))
        def cleanup_worker():
            proc.join(5)
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
            if proc.is_alive():
                proc.kill()
                proc.join()
            proc.close()

        with cloud._cloud_db(self.path):
            proc.start()
            self.addCleanup(cleanup_worker)
            # Windows spawn may import the suite from a slow network/WSL mount.
            self.assertTrue(ready.wait(60), '同步子进程启动超时')
            self.assertFalse(requested.wait(0.25))
            # 模拟第一个同步的回执；进程锁不影响本地 CRM 编辑。
            self.execute("UPDATE customers SET feishu_dirty=0, feishu_record_id='already-created'")
        self.synced(results.get(timeout=30), 0, 0)
        proc.join(15)
        self.assertEqual(proc.exitcode, 0)

    def test_feishu_legacy_table_auto_heals_missing_persona_columns(self):
        self.customer()
        crm_db.set_settings(self.conn, {'cloud_include_persona': '1'})
        created_fields = []
        attempted_once = False

        def hook(method, url, body):
            nonlocal attempted_once
            if url.endswith('/fields'):
                created_fields.append(body['field_name'])
                return {'code': 0, 'data': {}}
            if '/records' in url and not attempted_once:
                attempted_once = True
                return {'code': 1254045, 'msg': 'FieldNameNotFound'}
            return None

        self.hook = hook
        self.synced(cloud.sync_feishu(self.path), 1, 0)
        self.assertIn('人际与社交圈', created_fields)
        self.assertIn('朋友圈画像', created_fields)

    def test_paused_task_completed_in_notion_pulls_back(self):
        self.customer()
        self.task('paused_page', status='暂缓', changed=0)
        self.execute("UPDATE followup_tasks SET notion_dirty=0, feishu_dirty=0")
        self.pages = [{'results': [{'id': 'paused_page'}], 'has_more': False}]
        res = cloud.sync_notion(self.path)
        self.synced(res, 1, 0)
        self.assertEqual(res['pulled_completed_tasks'], 1)
        self.assertEqual(self.conn.execute('SELECT status FROM followup_tasks').fetchone()[0], '已完成')


if __name__ == '__main__':
    unittest.main()
