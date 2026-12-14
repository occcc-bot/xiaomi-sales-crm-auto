"""只在临时合成库上跑真实 HTTP 解析和 SQLite 事务；不用监听端口、微信或云服务。"""
from __future__ import annotations

import io
import json
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "skills" / "xiaomi-crm-daily" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import web_server as web  # noqa: E402

crm_db = web.crm_db
HOST = "127.0.0.1:8799"
PROFILE = "/api/customers/test-a"


class WebTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = pathlib.Path(temp.name) / "synthetic.db"
        self.db = crm_db.connect_db(self.path)
        self.addCleanup(self.db.close)
        with self.db:
            self.db.executemany("""
                INSERT INTO customers(wxid,role,customer_name,created_at,updated_at) VALUES(?,?,?,'','')
            """, [("test-a", "customer", "合成甲"), ("test-b", "pending", "合成乙")])

        class Handler(web.CrmRequestHandler):
            db_path = self.path

        self.handler = Handler
        self.push = self.mock(Handler, "_trigger_bg_cloud_push")
        for name in ("init_feishu_tables", "sync_feishu", "init_notion_databases", "sync_notion"):
            self.mock(web.cloud_sync, name, return_value={"success": True})

    def mock(self, target, name, **options):
        p = patch.object(target, name, **options)
        self.addCleanup(p.stop)
        return p.start()

    def request(self, method, path, body=None, expected=200, **headers):
        data = body if isinstance(body, bytes) else json.dumps(body if body is not None else {}).encode()
        if method in ("GET", "DELETE") and body is None:
            data = b""
        fields = {"Host": HOST, "Content-Type": "application/json", "Content-Length": str(len(data)), **headers}
        lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in fields.items())]
        incoming = io.BytesIO(("\r\n".join(lines) + "\r\n\r\n").encode() + data)
        outgoing = io.BytesIO()
        stream = SimpleNamespace(makefile=lambda *args: incoming, sendall=outgoing.write)
        server = SimpleNamespace(server_address=("127.0.0.1", 8799))
        self.handler(stream, ("127.0.0.1", 1234), server)
        head, raw = outgoing.getvalue().split(b"\r\n\r\n", 1)
        self.assertEqual(int(head.split()[1]), expected, raw.decode(errors="replace"))
        self.assertIn(b"Cache-Control: no-store", head)
        self.assertNotIn(b"Access-Control-Allow-Origin", head)
        if expected == 302:
            return head.decode()
        result = json.loads(raw)
        self.assertEqual(result["success"], expected < 400)
        return result

    def create(self, date=None, **kwargs):
        body = {"wxid": "test-a", "suggested_action": "合成行动", "followup_date": date or crm_db.today_str(), **kwargs}
        return self.request("POST", "/api/tasks", body)["id"]

    def summary(self):
        return self.db.execute("SELECT next_followup_at,next_followup_label,ai_suggestion FROM customers WHERE wxid='test-a'").fetchone()

    def locks(self):
        return set(json.loads(self.db.execute("SELECT locked_fields FROM customers WHERE wxid='test-a'").fetchone()[0]))

    def task(self, task_id):
        return self.db.execute("SELECT * FROM followup_tasks WHERE id=?", (task_id,)).fetchone()

    def promise(self):
        with self.db:
            mid = self.db.execute("""
                INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,created_at)
                VALUES('test-a','msg1',1,'','me','text','我会准备合成报价','')
            """).lastrowid
            crm_db.workflow.record_commitment(self.db, "test-a", {
                "message_id": mid, "owner": "sales", "due_at": "2032-03-13 14:30",
                "content": "合成报价", "evidence": "准备合成报价",
            }, [mid])
        return self.db.execute("SELECT id FROM commitments").fetchone()[0]

    def test_public_inbox_ignores_remote_paths_and_rejects_demo(self):
        inbox = self.path.parent / 'inbox'
        row = {'message_id':'m1', 'contact_id':'c1', 'sender':'sales', 'content':'测试', 'timestamp':'2030-01-01 12:00'}
        (self.path.parent/'other.json').write_text(json.dumps([row]), encoding='utf-8')
        api = '/api/inbox/sync'
        self.assertEqual(self.request('POST', api, {'inbox':'..'})['coverage'], 'empty')
        (inbox/'valid.json').write_text(json.dumps([row]), encoding='utf-8')
        self.assertEqual(self.request('POST', api)['messages_inserted'], 1)
        self.assertEqual(self.request('POST', api)['messages_inserted'], 0)
        self.handler.demo_only = True
        self.request('POST', api, expected=400)

    def test_soft_exclusion_and_restore_both_routes(self):
        ids = [self.create(), self.create("2001-01-01"), self.create(), self.create()]
        for task_id, status in zip(ids[2:], ("暂缓", "已完成")):
            self.request("PATCH", f"/api/tasks/{task_id}", {"status": status})
        with self.db:
            self.db.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,voice_wav_path,
                voice_transcribed,created_at) VALUES('test-a','1',1,'','peer','voice','synthetic.wav',0,'')""")
            self.db.execute("INSERT INTO moments(wxid,sns_uid,create_time,time_text,created_at) VALUES('test-a','1',1,'','')")
        original = [dict(self.task(i)) for i in ids]
        for role in ("ignored", "colleague", "pending", "unknown"):
            self.push.reset_mock()
            if role in ("ignored", "unknown"):
                self.request("PATCH", PROFILE, {"role": role})
            else:
                self.request("POST", "/api/triage/batch", {"role": role, "wxids": ["test-a"]})
            self.assertEqual([dict(self.task(i)) for i in ids], original)
            self.assertEqual(self.locks(), set() if role in ("pending", "unknown") else {"role"})
            overview = self.request("GET", "/api/overview")
            for key in ("today", "overdue", "completed", "customers"):
                self.assertEqual(overview["counts"][key], 0)
            self.assertFalse(any(overview["pipeline"].values()))
            for view in ("today", "overdue", "completed", "all_tasks"):
                self.assertEqual(self.request("GET", "/api/views/" + view)["items"], [])
            self.assertEqual(self.request("GET", PROFILE)["tasks"], [])
            self.request("POST", "/api/tasks", {"wxid": "test-a", "suggested_action": "拒绝"}, 400)
            self.request("PATCH", f"/api/tasks/{ids[0]}", {"status": "已完成"}, 404)
            self.request("DELETE", f"/api/tasks/{ids[1]}", expected=404)
            self.push.assert_not_called()
            if role in ("ignored", "unknown"):
                self.request("POST", "/api/triage/batch", {"role": "customer", "wxids": ["test-a"]})
            else:
                self.request("PATCH", PROFILE, {"role": "customer"})
            self.push.assert_called_once()
            self.assertEqual(self.locks(), {"role"})
            self.assertEqual(self.summary()[0], "2001-01-01")
            self.assertEqual(self.request("GET", "/api/views/all_tasks")["count"], 4)
            restored = self.request("GET", "/api/overview")
            self.assertEqual([restored["counts"][k] for k in ("today", "overdue", "completed")], [1, 1, 1])
            self.assertEqual(restored["pipeline"], dict(pending_voices=1, unarchived_messages=1,
                             unarchived_moments=1, notion_dirty=5, feishu_dirty=5))
        self.request("PATCH", f"/api/tasks/{ids[1]}", {"status": "已完成"})
        self.assertEqual(self.summary()[0], crm_db.today_str())

    def test_field_locks_only_changes_and_explicit_triage(self):
        body = {"customer_name": "合成甲", "role": "customer", "intent_model": "SU7", "locked_fields": "[\"wxid\"]"}
        self.request("PATCH", PROFILE, body)
        self.assertEqual(self.locks(), {"intent_model"})
        rev = self.request("GET", PROFILE)["customer"]["revision"]
        self.assertEqual(self.request("PATCH", PROFILE, body)["updated"], 0)
        self.assertEqual(self.request("GET", PROFILE)["customer"]["revision"], rev)
        self.request("PATCH", PROFILE, {"profile_notes": "人工纪要", "intent_model": ""})
        triage = {"wxids": ["test-a", "test-a"], "role": "customer"}
        self.assertEqual(self.request("POST", "/api/triage/batch", triage)["updated"], 1)
        self.assertEqual(self.locks(), {"intent_model", "profile_notes", "role"})
        self.request("POST", "/api/triage/batch", {**triage, "role": "pending"})
        self.assertEqual(self.locks(), {"intent_model", "profile_notes"})
        self.request("PATCH", PROFILE, {"role": "typo"}, 400)
        self.request("POST", "/api/triage/batch", {"wxids": "test-a", "role": "customer"}, 400)
        self.request("PATCH", "/api/customers/missing", {"role": "customer"}, 404)

    def test_profile_task_is_stable_and_clearing_is_scoped(self):
        other = self.create("2032-10-10")
        with self.db:
            self.db.execute("UPDATE followup_tasks SET source='ai',is_locked=0,status_dirty=0 WHERE id=?", (other,))
        # 回填当前摘要不应把已有的 AI 任务复制为人工任务。
        self.request("PATCH", PROFILE, {"next_followup_at": "2032-10-10", "profile_notes": "更新备注"})
        self.assertEqual(len(self.request("GET", PROFILE)["tasks"]), 1)
        direct = self.create("2032-09-09", suggested_action="独立人工任务")
        payload = {"next_followup_at": "2032-02-29", "next_followup_label": "下午", "ai_suggestion": "人工邀约"}
        self.request("PATCH", PROFILE, payload)
        self.request("PATCH", PROFILE, payload)
        self.assertEqual(tuple(self.summary()), ("2032-02-29", "下午", "人工邀约"))
        tasks = self.request("GET", PROFILE)["tasks"]
        self.assertEqual(len(tasks), 3)
        profile = tasks[0]
        self.assertEqual((profile["source"], profile["is_locked"], profile["task_key"]), ("manual", 1, "profile"))
        self.request("PATCH", PROFILE, {"ai_suggestion": "改为回电"})
        self.assertEqual(self.task(profile["id"])["suggested_action"], "改为回电")
        self.request("PATCH", PROFILE, {"next_followup_at": "2032-03-07"})
        self.assertEqual(self.task(profile["id"])["followup_date"], "2032-03-07")
        self.assertNotEqual(self.summary()[1], "下午")
        self.request("PATCH", PROFILE, {"next_followup_at": ""})
        self.assertEqual(self.task(profile["id"])["status"], "已取消")
        self.assertEqual(self.summary()[0], "2032-09-09")
        for task_id in (other, direct):
            self.assertEqual(self.task(task_id)["status"], "待处理")
        self.request("PATCH", PROFILE, payload)
        self.assertEqual(self.task(profile["id"])["status"], "待处理")
        self.assertEqual(len(self.request("GET", PROFILE)["tasks"]), 3)

    def test_task_lifecycle_and_soft_delete(self):
        first = self.create("2030-03-04")
        second = self.create("2030-04-05")
        self.assertEqual(self.summary()[0], "2030-03-04")
        self.assertEqual(self.task(first)["source"], "manual")
        self.assertEqual(self.task(first)["is_locked"], 1)
        self.assertNotEqual(self.task(first)["task_key"], self.task(second)["task_key"])
        with self.db:
            self.db.execute("UPDATE followup_tasks SET source='ai',is_locked=0,status_dirty=0 WHERE id=?", (second,))
        url = f"/api/tasks/{second}"
        self.request("PATCH", url, {"followup_date": "2030-02-02", "source": "manual", "is_locked": 0})
        task = self.task(second)
        self.assertEqual((task["is_locked"], task["status_dirty"], task["source"]), (1, 0, "ai"))
        self.assertEqual(self.summary()[0:2], ("2030-02-02", "2030-02-02"))
        for status, expected in (("暂缓", "2030-03-04"), ("待处理", "2030-02-02"), ("已完成", "2030-03-04")):
            self.request("PATCH", url, {"status": status})
            self.assertEqual(self.summary()[0], expected)
            self.assertEqual(self.task(second)["status_dirty"], 1)
        self.request("DELETE", f"/api/tasks/{first}")
        self.assertEqual(self.task(first)["status"], "已取消")
        self.assertEqual(tuple(self.summary()), ("", "", ""))
        self.assertEqual(self.request("GET", "/api/overview")["counts"]["cancelled"], 1)
        history = self.request("GET", "/api/views/all_tasks")["items"]
        self.assertEqual([t["id"] for t in history if t["status"] == "已取消"], [first])
        self.assertEqual(self.request("GET", "/api/views/cancelled?q=unmatched")["items"], [])
        self.request("PATCH", f"/api/tasks/{first}", {"status": "待处理"})
        self.assertEqual(self.request("GET", "/api/views/cancelled")["items"], [])
        self.assertEqual(self.summary()[0], "2030-03-04")

    def test_date_validation_and_transaction_rollback(self):
        task_id = self.create("2032-02-29")
        url = f"/api/tasks/{task_id}"
        self.push.reset_mock()
        for bad in ("2031-02-29", "2032-2-1", "20320229", "2032-02-29T09:00", " 2032-02-29", "0000-01-01", None, 20240101):
            self.request("POST", "/api/tasks", {"wxid": "test-a", "suggested_action": "验证", "followup_date": bad}, 400)
            self.request("PATCH", url, {"followup_date": bad}, 400)
            for field in ("next_followup_at", "scheduled_test_drive_at"):
                self.request("PATCH", PROFILE, {field: bad, "customer_name": "不可写入"}, 400)
        self.request("PATCH", url, {"followup_date": ""}, 400)
        self.request("PATCH", url, {"status": "随意"}, 400)
        with patch.object(crm_db, "refresh_next_followup", side_effect=RuntimeError("synthetic-secret")):
            result = self.request("PATCH", url, {"status": "已完成"}, 500)
            self.assertNotIn("synthetic-secret", result["error"])
        self.assertEqual(self.task(task_id)["status"], "待处理")
        self.assertEqual(self.summary()[0], "2032-02-29")
        self.assertEqual(self.locks(), set())
        self.push.assert_not_called()

    def test_workflow_and_commitments_in_both_directions(self):
        cid = self.promise()
        url = f"/api/commitments/{cid}"
        overview = self.request("GET", "/api/overview")
        self.assertEqual(overview["workflow"], crm_db.workflow_summary(self.db))
        detail = self.request("GET", PROFILE)
        self.assertEqual(detail["commitments"], overview["commitments"])
        self.assertEqual(detail["commitments"][0]["id"], cid)
        task_id = detail["tasks"][0]["id"]
        task_url = f"/api/tasks/{task_id}"
        self.request("PATCH", task_url, {"followup_date": "2032-04-01"})
        self.assertEqual(self.request("GET", PROFILE)["commitments"][0]["due_at"], "2032-04-01 14:30")
        self.assertEqual(self.summary()[1], "2032-04-01 14:30")
        self.request("PATCH", task_url, {"status": "已完成"})
        self.assertEqual(self.request("GET", PROFILE)["commitments"], [])
        self.request("PATCH", task_url, {"status": "待处理"})
        self.assertEqual(len(self.request("GET", PROFILE)["commitments"]), 1)
        self.request("PATCH", PROFILE, {"role": "ignored"})
        self.assertEqual(self.request("GET", "/api/overview")["commitments"], [])
        self.request("PATCH", url, {"status": "已履行"}, 404)
        self.request("PATCH", PROFILE, {"role": "customer"})
        self.request("PATCH", url, {"status": "待履行"}, 400)
        self.request("PATCH", "/api/commitments/9999", {"status": "已取消"}, 404)
        for status, expected in (("已履行", "已完成"), ("已取消", "已取消")):
            self.request("PATCH", task_url, {"status": "待处理"})
            self.push.reset_mock()
            self.request("PATCH", url, {"status": status})
            self.push.assert_called_once()
            self.assertEqual(self.task(task_id)["status"], expected)
            self.assertEqual(self.summary()[0], "")
            self.assertEqual(self.request("GET", "/api/overview")["commitments"], [])

    def test_settings_roundtrip_masks_secrets_and_protects_bindings(self):
        url = "/api/settings"
        initial = self.request("GET", url)["settings"]
        self.assertEqual([initial[k] for k in web.PRIVACY_KEYS], ["0"] * 3)
        secret = {"notion_token": "sensitive-token-9999", "feishu_app_secret": "a-secret-1234",
                  "feishu_app_token": "baseSecretSynthetic", "other_secret": "never-return-this"}
        link = "https://example.feishu.cn/base/" + secret["feishu_app_token"]
        crm_db.set_settings(self.db, {**secret, "feishu_app_url": link, "notion_customers_url": "javascript:alert(1)",
                                     "feishu_customers_table_id": "protected", "notion_customers_db_id": "protected"})
        cfg = self.request("GET", url)["settings"]
        state = self.request("GET", "/api/overview")
        for value in secret.values():
            self.assertNotIn(value, str((cfg, state)))
        self.assertNotIn("other_secret", cfg)
        for key in web.SECRET_KEYS:
            self.assertTrue(cfg[key + "_configured"])
        self.assertEqual(cfg["notion_customers_url"], "")
        base_url = cfg["feishu_app_url"]
        self.assertTrue(base_url.startswith(f"http://{HOST}/api/cloud/feishu/open/"))
        self.assertEqual(base_url.split("/")[-1], cfg["feishu_app_token"])
        self.assertIn("Location: " + link, self.request("GET", base_url.removeprefix(f"http://{HOST}"), expected=302))
        self.request("POST", url, {"feishu_app_token": cfg["feishu_app_token"]})
        self.assertFalse(state["cloud"]["notion_ready"])
        self.assertFalse(state["cloud"]["feishu_ready"])
        self.request("POST", url, {**cfg, "feishu_app_token": cfg["feishu_app_url"], "notion_customers_db_id": "replace"})
        self.request("POST", url, {"notion_token": "", "feishu_app_secret": "a-se••••••••1234", "feishu_app_token": "****",
                                   "other_secret": "unsafe", "notion_auto_push": True,
                                   "cloud_include_raw": 1, "cloud_include_wxid": "1", "cloud_include_persona": True})
        saved = crm_db.get_settings(self.db)
        self.assertEqual({k: saved[k] for k in secret}, secret)
        self.assertEqual(saved["notion_customers_db_id"], "protected")
        self.assertTrue(all(saved[k] == "1" for k in web.PRIVACY_KEYS))
        self.request("POST", url, {"cloud_include_raw": False, "cloud_include_wxid": "yes"}, 400)
        self.assertEqual(crm_db.get_settings(self.db)["cloud_include_raw"], "1")
        self.request("POST", url, {"cloud_include_raw": False, "notion_token": "new-secret"})
        self.assertEqual(crm_db.get_settings(self.db)["notion_token"], "new-secret")
        self.assertEqual(self.request("GET", url)["settings"]["cloud_include_raw"], "0")

    def test_stale_feishu_link_cannot_override_binding(self):
        old_url = "https://example.feishu.cn/base/oldBase"
        crm_db.set_settings(self.db, {"feishu_app_url": old_url, "feishu_app_token": "currentBase",
                                      "feishu_customers_table_id": "customers", "feishu_tasks_table_id": "tasks",
                                      "feishu_app_id": "app", "feishu_app_secret": "secret"})
        settings = "/api/settings"
        self.assertEqual(self.request("GET", settings)["settings"]["feishu_app_url"], "")
        self.request("POST", settings, {"feishu_app_token": old_url})
        self.assertEqual(crm_db.get_settings(self.db)["feishu_app_token"], "currentBase")
        self.assertTrue(self.request("GET", "/api/overview")["cloud"]["feishu_ready"])
        self.request("POST", settings, {"feishu_app_token": "https://example.feishu.cn/base/changedBase"})
        updated = crm_db.get_settings(self.db)
        self.assertEqual(updated["feishu_app_token"], "changedBase")
        self.assertFalse(updated["feishu_tasks_table_id"] or updated["feishu_customers_table_id"])
        self.assertFalse(self.request("GET", "/api/overview")["cloud"]["feishu_ready"])
        old_link = self.request("GET", settings)["settings"]["feishu_app_url"]
        self.request("POST", settings, {"feishu_app_token": "https://example.feishu.cn/base/newBase"})
        self.request("GET", old_link.removeprefix(f"http://{HOST}"), expected=404)

    def test_cloud_results_do_not_echo_provider_data(self):
        err = "synthetic-private-cloud-response"
        web.cloud_sync.init_feishu_tables.return_value = {"success": True, "app_token": err, "app_url": err}
        self.assertNotIn(err, str(self.request("POST", "/api/cloud/feishu/init")))
        web.cloud_sync.sync_notion.return_value = {"success": True, "pushed_tasks": 3, "errors": [err]}
        partial = self.request("POST", "/api/cloud/notion/sync", {"force_all": True}, 502)
        web.cloud_sync.sync_notion.assert_called_once_with(self.path, force_all=True)
        self.assertEqual((partial["pushed_tasks"], partial["error_count"]), (3, 1))
        self.assertNotIn(err, str(partial))
        web.cloud_sync.sync_feishu.side_effect = RuntimeError(err)
        self.assertNotIn(err, str(self.request("POST", "/api/cloud/feishu/sync", {}, 502)))
        failed = self.request("GET", "/api/overview")["cloud"]
        self.assertTrue(failed["feishu_last_error"] and failed["notion_last_error"])
        self.assertNotIn(err, str(crm_db.get_settings(self.db)))
        web.cloud_sync.sync_notion.return_value = {"success": True, "pushed_tasks": 2, "errors": []}
        self.request("POST", "/api/cloud/notion/sync")
        self.assertEqual(self.request("GET", "/api/overview")["cloud"]["notion_last_error"], "")

    def test_demo_and_private_media_are_not_exportable(self):
        outside = self.path.parent / "not-media.png"
        outside.write_bytes(b"synthetic")
        with self.db:
            self.db.execute("UPDATE customers SET is_demo=1 WHERE wxid='test-a'")
            mid = self.db.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,
                media_path,created_at) VALUES('test-a','image',1,'','peer','image',?,'')""", (str(outside),)).lastrowid
        task = self.create()
        self.request("POST", "/api/demo/seed", expected=409)
        self.assertEqual(self.task(task)["is_demo"], 1)
        pipeline = self.request("GET", "/api/overview")["pipeline"]
        self.assertEqual((pipeline["notion_dirty"], pipeline["feishu_dirty"]), (0, 0))
        self.assertEqual(self.request("GET", PROFILE)["messages"][0]["image_url"], "")
        self.request("GET", f"/api/media/{mid}?kind=media", expected=404)

    def test_loopback_host_origin_and_json_guards(self):
        with patch.object(web, "ExclusiveHTTPServer") as server:
            for host in ("0.0.0.0", "::", "192.0.2.1", "example.invalid", ""):
                with self.assertRaises(ValueError):
                    web.bind_first_free_port(host, 8799, self.handler)
            server.assert_not_called()
        self.assertEqual(web._loopback("::1"), "::1")
        self.assertEqual(web._loopback("localhost"), "127.0.0.1")
        url = "/api/settings"
        for headers in ({"Host": "example.invalid:8799"}, {"Host": "127.0.0.1:8788"},
                        {"Origin": "null"}, {"Origin": "http://localhost:8799"}, {"Origin": "http://127.0.0.1:8800"},
                        {"Origin": "https://" + HOST}, {"Referer": "https://example.invalid/"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            self.request("GET", url, expected=403, **headers)
            self.request("POST", url, {"cloud_include_raw": True}, 403, **headers)
        self.request("OPTIONS", url, expected=403, Origin="https://example.invalid")
        self.request("POST", url, {}, 415, **{"Content-Type": "text/plain"})
        self.request("POST", url, b"[]", 400)
        self.request("POST", url, b"{", 400)
        self.request("POST", url, b"", 413, **{"Content-Length": "3000000"})
        self.assertNotIn("cloud_include_raw", crm_db.get_settings(self.db))
        self.request("POST", url, {"cloud_include_raw": True}, Origin="http://" + HOST)
        self.assertEqual(crm_db.get_settings(self.db)["cloud_include_raw"], "1")

    def test_customer_detail_long_term_stats_and_social_persona_lock(self):
        with self.db:
            self.db.execute("""INSERT INTO messages(wxid,msg_uid,create_time,time_text,direction,msg_type,content,created_at)
                VALUES('test-a','p1',1733059800,'2026-12-01 21:05:00','peer','text','咨询金融方案','')""")
            self.db.execute("""INSERT INTO moments(wxid,sns_uid,create_time,time_text,content,comments_json,created_at)
                VALUES('test-a','s1',1733060000,'2026-12-01 21:10','看车实拍',?,'')""",
                (json.dumps({"location": "旗舰展厅", "likes": ["闺蜜甲"], "comments": [{"author": "闺蜜甲", "text": "好看"}]}, ensure_ascii=False),))
        self.request("PATCH", PROFILE, {"social_relations": "闺蜜甲积极支持", "moments_profile": "晚间高频发圈"})
        self.assertEqual(self.locks(), {"social_relations", "moments_profile"})
        detail = self.request("GET", PROFILE)
        self.assertEqual(detail["customer"]["social_relations"], "闺蜜甲积极支持")
        self.assertEqual(detail["long_term_stats"]["top_moments_interactors"][0]["name"], "闺蜜甲")
        self.assertEqual(detail["moments"][0]["interactions"]["location"], "旗舰展厅")

    def test_summary_fields_not_locked_ai_task_edit_and_feishu_token_clear(self):
        ai_tid = self.create("2032-06-01", suggested_action="AI初始建议", followup_time_label="10:30")
        with self.db:
            self.db.execute("UPDATE followup_tasks SET source='ai', is_locked=0 WHERE id=?", (ai_tid,))
        crm_db.refresh_next_followup(self.db, "test-a")
        self.db.commit()
        self.request("PATCH", PROFILE, {"ai_suggestion": "人工微调AI建议"})
        self.assertEqual(self.locks(), set())
        self.assertEqual((self.task(ai_tid)["suggested_action"], self.task(ai_tid)["is_locked"]), ("人工微调AI建议", 1))
        # Rescheduling preserves explicit clock time 10:30
        self.request("PATCH", f"/api/tasks/{ai_tid}", {"followup_date": "2032-06-05"})
        self.assertEqual(self.task(ai_tid)["followup_time_label"], "10:30")
        # Explicitly empty feishu_app_token clears binding for fresh Bitable creation
        crm_db.set_settings(self.db, {"feishu_app_token": "tok1", "feishu_customers_table_id": "t1", "feishu_tasks_table_id": "t2"})
        self.request("POST", "/api/settings", {"feishu_app_token": ""})
        cfg = crm_db.get_settings(self.db)
        self.assertEqual((cfg.get("feishu_app_token"), cfg.get("feishu_customers_table_id")), ("", ""))


if __name__ == "__main__":
    unittest.main()
