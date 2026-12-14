"""收件箱合成数据回归；不安装软件、不联网。"""
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'skills/xiaomi-crm-daily/scripts'), str(ROOT)]
import crm_db
import crm_workflow
import install_skill
import sync_wechat as sync


def message(uid='1', **kwargs):
    return dict(contact_id='c', message_id=uid, sender='customer', timestamp='2018-01-01 10:23:00',
                content='试驾', **kwargs)


def voice(uid, path):
    row = message(uid, msg_type='voice', voice_path=path)
    del row['content']
    return row


def make_wav(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        out.writeframes(b'\x11\x00' * 160)


class InboxTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.db = self.home / 'crm.db'
        self.inbox = self.home / 'inbox'
        self.inbox.mkdir()
        env = patch.dict(os.environ, XIAOMI_CRM_HOME=str(self.home), XIAOMI_CRM_DB=str(self.db))
        env.start()
        self.addCleanup(env.stop)

    def cli(self, *args):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = sync.main(['--db', str(self.db), *args])
        result = json.loads(stdout.getvalue())
        self.assertEqual(code, 0 if result['success'] else 1)
        return result

    def export(self, *rows, name='messages.json'):
        path = self.inbox / name
        path.write_text(json.dumps({'messages': rows}, ensure_ascii=False), encoding='utf-8-sig')
        return path

    def rows(self, sql):
        with closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql).fetchall()

    def test_default_empty_and_custom_inbox(self):
        self.inbox.rmdir()
        empty = sync.sync_inbox()
        self.assertEqual((empty['success'], empty['coverage'], empty['errors']), (True, 'empty', []))
        self.assertTrue(self.inbox.is_dir())
        self.export(message())
        other = self.home / 'other'
        other.mkdir()
        make_wav(other / 'alone.wav')
        self.assertEqual(self.cli('--inbox', str(other))['coverage'], 'empty')
        (other / 'one.json').write_text(json.dumps([message('old')]), encoding='utf-8')
        self.assertEqual(self.cli('--inbox', str(other), '--days', '2')['messages_inserted'], 1)
        self.assertEqual(self.rows('SELECT msg_uid FROM messages'), [('old',)])

    def test_formats_hash_and_record_dedup(self):
        first = self.export(message())
        os.utime(first, (1, 1))
        (self.inbox / 'copy.json').write_bytes(first.read_bytes())
        (self.inbox / 'more.JSONL').write_text('\n' + json.dumps(message('2')) + '\n', encoding='utf-8-sig')
        (self.inbox / 'other.csv').write_text('wxid,msg_uid,direction,time_text,content\r\n'
            'c,3,me,2019-04-10 11:02:00,"一,二"\r\nc,1,peer,2018-01-01,重复\r\n', encoding='utf-8-sig')
        with patch.object(crm_workflow, 'import_records', wraps=crm_workflow.import_records) as importer:
            out = self.cli('--days', '2')
            self.assertEqual(importer.call_count, 3)
            self.assertEqual((out['success'], out['coverage']), (True, 'ok'))
            self.assertEqual((out['files_seen'], out['files_imported'], out['files_skipped']), (4, 3, 1))
            self.assertEqual((out['messages_inserted'], out['messages_skipped']), (3, 1))
            first.rename(self.inbox / 'renamed.json')
            repeat = self.cli()
            self.assertEqual((repeat['coverage'], repeat['files_skipped'], repeat['messages_inserted']), ('ok', 4, 0))
            self.assertEqual(importer.call_count, 3)
        self.export(message('4'), name='renamed.json')
        self.assertEqual(self.cli()['messages_inserted'], 1)
        self.assertEqual(self.rows("SELECT content FROM messages WHERE msg_uid='3'"), [('一,二',)])
        self.assertEqual(self.rows('SELECT role, last_contact_at FROM customers'), [('pending', '2019-04-10 11:02')])

    def test_errors_partial_retry_and_workflow_summary(self):
        self.export(message('valid'), {}, name='a.json')
        self.export(message('other'), name='z.json')
        (self.inbox / 'bad.jsonl').write_bytes(b'\xff')
        (self.inbox / 'broken.json').write_bytes(b'{')
        out = self.cli()
        self.assertEqual((out['success'], out['coverage'], out['files_failed']), (False, 'partial', 3))
        self.assertEqual(len(out['errors']), 3)
        self.assertEqual(self.rows('SELECT msg_uid FROM messages'), [('other',)])
        with closing(crm_db.connect_db(self.db)) as conn:
            self.assertTrue(crm_workflow.workflow_summary(conn)['source_partial'])
        self.export(message('valid'), name='a.json')
        (self.inbox / 'bad.jsonl').unlink()
        (self.inbox / 'broken.json').unlink()
        out = self.cli()
        self.assertEqual((out['coverage'], out['messages_inserted'], out['files_skipped']), ('ok', 1, 1))
        with closing(crm_db.connect_db(self.db)) as conn:
            self.assertFalse(crm_workflow.workflow_summary(conn)['source_partial'])

    def test_wav_atomicity_retry_and_existing_transcript(self):
        self.export(message('text'), voice('v1', 'audio/one.wav'), voice('v2', 'two.wav'))
        source = self.inbox / 'audio/one.wav'
        make_wav(source)
        with patch.object(sync.subprocess, 'run', side_effect=AssertionError('WAV 不应调用外部程序')) as run:
            for broken in (None, b'no audio', source.read_bytes()[:-2]):
                if broken:
                    (self.inbox / 'two.wav').write_bytes(broken)
                self.assertEqual(self.cli()['coverage'], 'partial')
                self.assertFalse(self.rows('SELECT id FROM messages'))
                self.assertFalse(list((self.home / 'media').rglob('*.wav')))
            make_wav(self.inbox / 'two.wav')
            out = self.cli()
            run.assert_not_called()
        self.assertEqual((out['voices_imported'], out['messages_inserted']), (2, 3))
        rows = self.rows("SELECT voice_wav_path,voice_transcribed FROM messages WHERE msg_type='voice'")
        self.assertEqual(len(rows), 2)
        for path, transcribed in rows:
            self.assertEqual(transcribed, 0)
            self.assertEqual(Path(path).parent, self.home / 'media/voices')
            self.assertEqual(Path(path).read_bytes(), source.read_bytes())
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE messages SET voice_transcribed=1,content='已转写' WHERE msg_uid='v1'")
        source.unlink()
        self.export(voice('v1', 'audio/one.wav'), voice('text', 'two.wav'), message('new'))
        self.assertEqual(self.cli()['voices_imported'], 0)
        self.assertEqual(self.rows("SELECT content,voice_transcribed FROM messages WHERE msg_uid='v1'"), [('已转写', 1)])
        self.assertEqual(self.rows("SELECT msg_type FROM messages WHERE msg_uid='text'"), [('text',)])

    def test_batch_csv_voice_and_repeated_id(self):
        make_wav(self.inbox / 'audio/a.wav')
        path = self.inbox / 'batch.csv'
        rows = ['wxid,msg_uid,direction,time_text,msg_type,voice_path']
        rows.extend(f'c,{i},peer,2020-05-01,voice,./audio/a.wav' for i in range(64))
        rows.append('c,1,peer,2020-05-01,voice,missing.wav')
        path.write_text('\n'.join(rows), encoding='utf-8')
        out = self.cli()
        self.assertEqual((out['coverage'], out['voices_imported'], out['messages_skipped']), ('ok', 64, 1))
        self.assertEqual(len(list((self.home / 'media/voices').glob('*.wav'))), 64)

    def test_skipped_contact_does_not_import_voice(self):
        self.export(message())
        self.cli()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE customers SET role='ignored'")
        self.export(voice('2', 'missing.wav'))
        out = self.cli()
        self.assertEqual((out['coverage'], out['messages_skipped'], out['voices_imported']), ('ok', 1, 0))

    def test_no_escape(self):
        outside = self.home / 'outside.wav'
        make_wav(outside)
        for name in ('../outside.wav', '..\\outside.wav', str(outside), 'C:\\audio.wav',
                     '//host/share/a.wav', 'nested/../../outside.wav', 'outside.wav:stream.wav'):
            with self.subTest(name=name):
                self.export(voice('v', name))
                self.assertEqual(self.cli()['coverage'], 'partial')
        self.assertFalse(self.rows('SELECT id FROM messages'))

    def test_no_linked_export_audio_or_output(self):
        outside = self.home / 'outside'
        make_wav(outside / 'v.wav')
        victim = outside / 'x.json'
        victim.write_text(json.dumps([message()]), encoding='utf-8')
        try:
            (self.inbox / 'a.json').symlink_to(victim)
        except OSError as exc:
            if os.name != 'nt' or getattr(exc, 'winerror', None) != 1314:
                raise
            # Non-admin Windows: test real NTFS reparse points and hard links instead.
            import _winapi
            def link_dir(link):
                _winapi.CreateJunction(str(outside), str(link))
            (self.inbox / 'a.json').hardlink_to(victim)
            (self.inbox / 'v.wav').hardlink_to(outside / 'v.wav')
        else:
            def link_dir(link):
                link.symlink_to(outside, target_is_directory=True)
            (self.inbox / 'v.wav').symlink_to(outside / 'v.wav')
        (self.inbox / 'b.json').hardlink_to(victim)
        link_dir(self.inbox / 'sub')
        self.export(voice('v', 'sub/v.wav'), name='c.json')
        self.export(voice('s', 'v.wav'), name='d.json')
        make_wav(self.inbox / 'ok.wav')
        self.export(voice('o', 'ok.wav'), name='e.json')
        link_dir(self.home / 'media')
        self.assertEqual(self.cli()['files_failed'], 5)
        self.assertEqual(self.cli('--inbox', str(self.inbox / 'sub'))['coverage'], 'partial')
        self.assertFalse(self.rows('SELECT id FROM messages'))
        self.assertFalse((outside / 'voices').exists())

    def test_silk_optional_decoder_retry(self):
        self.export(voice('v', 'voice.silk'))
        (self.inbox / 'voice.silk').write_bytes(b'synthetic')
        with patch.object(sync.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'mock')):
            out = self.cli()
            self.assertEqual(out['coverage'], 'partial')
            self.assertIn('SILK', out['errors'][0]['error'])
        self.assertFalse(self.rows('SELECT id FROM messages'))

        def decode(src, dst, sample_rate):
            self.assertEqual(sample_rate, 16000)
            self.assertEqual(src.read(), b'synthetic')
            dst.write(b'\x00\x00' * 80)

        python = self.home / 'voice-venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        python.parent.mkdir(parents=True)
        python.touch()

        def worker(args, **kwargs):
            self.assertEqual(args[0], str(python))
            self.assertIn('-I', args)
            # 仅执行脚本内固定的 -c 代码，用合成模块检查 pysilk 0.2.9 的文件对象接口。
            with patch.dict(sys.modules, pysilk=SimpleNamespace(decode=decode)), \
                    patch.object(sys, 'argv', ['-c', *args[-2:]]):
                exec(args[args.index('-c') + 1], {})

        with patch.object(sync.subprocess, 'run', side_effect=worker):
            self.assertEqual(self.cli()['voices_imported'], 1)
        with wave.open(self.rows('SELECT voice_wav_path FROM messages')[0][0], 'rb') as audio:
            self.assertEqual(audio.getparams()[:4], (1, 2, 16000, 80))

    def test_failed_callback_rolls_back_and_closes_connection(self):
        self.export(voice('v', 'v.wav'))
        make_wav(self.inbox / 'v.wav')
        conn = crm_db.connect_db(self.db)
        self.addCleanup(conn.close)
        with patch.object(crm_db, 'connect_db', return_value=conn), \
                patch.object(crm_db, 'refresh_contact_stats', side_effect=RuntimeError('private detail')):
            result = self.cli()
        self.assertEqual(result['coverage'], 'partial')
        self.assertNotIn('private detail', str(result))
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute('SELECT 1')
        self.assertFalse(list((self.home / 'media').rglob('*.wav')))
        self.assertEqual(self.cli()['voices_imported'], 1)

    def test_installer_opt_in_and_reuse(self):
        python = self.home / 'voice-venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        with patch.object(install_skill, 'install_to'), patch.object(install_skill.subprocess, 'run') as run, \
                redirect_stdout(io.StringIO()), patch.object(sys, 'argv', ['install_skill.py', '--crm-only']):
            install_skill.main()
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][-1], 'init')
            sys.argv.append('--with-voice')
            run.reset_mock()
            run.return_value.returncode = 1
            install_skill.main()
            commands = [c.args[0] for c in run.call_args_list]
            self.assertTrue(any('venv' in c for c in commands))
            self.assertEqual(sum('import pysilk' in c[-1] for c in commands), 2)
            installs = [c for c in commands if 'pip' in c]
            self.assertEqual(len(installs), 1)
            self.assertEqual((installs[0][0], installs[0][-1]), (str(python), 'silk-python'))
            python.parent.mkdir(parents=True)
            python.touch()
            run.reset_mock()
            run.return_value.returncode = 0
            install_skill.main()
            self.assertFalse(any('pip' in c.args[0] or 'venv' in c.args[0] for c in run.call_args_list))

    def test_moments_inbox_import_and_interaction_refresh(self):
        payload = {
            'messages': [message('m1')],
            'moments': [{
                'sns_uid': 'sns_01',
                'contact_id': 'c',
                'timestamp': '2026-12-10 18:30',
                'content': '周末带家人露营',
                'location': '森林公园',
                'likes': ['爱人'],
                'comments': [{'author': '爱人', 'text': '换台后备箱大的车'}],
            }],
        }
        (self.inbox / 'with_moments.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        out = self.cli()
        self.assertEqual((out['success'], out['messages_inserted'], out['moments_imported']), (True, 1, 1))
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE moments SET archived=1 WHERE sns_uid='sns_01'")
        payload['moments'][0]['likes'].append('老车主朋友')
        (self.inbox / 'with_moments_v2.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        out2 = self.cli()
        self.assertEqual(out2['moments_imported'], 1)
        archived, raw_comments = self.rows("SELECT archived, comments_json FROM moments WHERE sns_uid='sns_01'")[0]
        self.assertEqual(archived, 0)
        self.assertIn('老车主朋友', raw_comments)
        # Blank sns_uid column in CSV must still import as chat message
        (self.inbox / 'mixed_cols.csv').write_text(
            'wxid,msg_uid,sns_uid,direction,time_text,content\n'
            'c,csv_msg_1,,peer,2026-12-11 10:00:00,带空动态列的普通消息\n',
            encoding='utf-8',
        )
        out3 = self.cli()
        self.assertEqual((out3['success'], out3['messages_inserted']), (True, 1))


if __name__ == '__main__':
    unittest.main()
