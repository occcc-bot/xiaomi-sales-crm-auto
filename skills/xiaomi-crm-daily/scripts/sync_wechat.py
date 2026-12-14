#!/usr/bin/env python3
"""仅交接用户已授权的本地导出文件；不按时间截断收件箱。"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, closing, contextmanager
import csv
import hashlib
import io
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat
import subprocess
import sys
import tempfile
import uuid
import wave

import crm_db
import crm_workflow


class InboxError(ValueError):
    """可安全返回给调用方的提示，不包含消息正文或本地绝对路径。"""


def _check_node(info, directory=False):
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not expected or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise InboxError('不允许链接或特殊文件')


@contextmanager
def _directory(root, parts=(), *, create=False):
    """POSIX 逐级固定目录描述符；Windows 拒绝重解析点（含目录联接）。"""
    with ExitStack() as stack:
        fd = None
        path = root
        for part in (None, *parts):
            if part is not None:
                path = path / part
            name = path if fd is None else part
            if create and part is not None:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            if os.name == 'nt':
                _check_node(path.lstat(), directory=True)
            else:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=fd)
                stack.callback(os.close, fd)
        yield path, fd


def _read_file(root, relative):
    if not isinstance(relative, str) or not relative or ':' in relative or '\x00' in relative:
        raise InboxError('需要收件箱内的相对文件路径')
    parts = [p for p in relative.replace('\\', '/').split('/') if p != '.']
    reserved = getattr(ntpath, 'isreserved', lambda p: PureWindowsPath(p).is_reserved())
    if not parts or any(not p or p.endswith((' ', '.')) or reserved(p) for p in parts):
        raise InboxError('不允许绝对路径、上级目录或保留文件名')
    with _directory(root, parts[:-1]) as (folder, fd):
        name = folder / parts[-1] if fd is None else parts[-1]
        _check_node(os.stat(name, dir_fd=fd, follow_symlinks=False))
        flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as source:
            _check_node(os.fstat(source.fileno()))
            return source.read()


def _decode_silk(data):
    # 只用 CRM 专用环境或当前解释器；不从导出目录导入模块，不在同步时安装。
    env = crm_db.default_crm_home() / 'voice-venv'
    python = env / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if env.is_symlink() or env.resolve() != env:
        raise InboxError('CRM 语音环境不能是目录链接')
    worker = '''
import pysilk, sys
with open(sys.argv[1], 'rb') as src, open(sys.argv[2], 'wb') as dst:
    pysilk.decode(src, dst, 16000)
'''
    with tempfile.TemporaryDirectory() as tmp:
        source, dest = Path(tmp) / 'input.silk', Path(tmp) / 'output.pcm'
        source.write_bytes(data)
        try:
            subprocess.run([str(python) if python.is_file() else sys.executable, '-I', '-B', '-c', worker,
                            str(source), str(dest)], cwd=tmp, check=True, timeout=60,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            pcm = dest.read_bytes()
        except (OSError, subprocess.SubprocessError) as exc:
            raise InboxError('SILK 解码失败，请检查文件及 CRM --with-voice 环境') from exc
    if not pcm or len(pcm) % 2:
        raise InboxError('SILK 未产生有效 PCM')
    output = io.BytesIO()
    with wave.open(output, 'wb') as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        wav.writeframes(pcm)
    return output.getvalue()


def _voice_data(inbox, relative):
    if not isinstance(relative, str) or not relative.lower().endswith(('.wav', '.silk')):
        raise InboxError('语音需要 voice_path 指向收件箱内的 WAV 或 SILK')
    data = _read_file(inbox, relative)
    if relative.lower().endswith('.silk'):
        return _decode_silk(data)
    try:
        with wave.open(io.BytesIO(data), 'rb') as wav:
            frames = wav.getnframes()
            size = frames * wav.getnchannels() * wav.getsampwidth()
            if not frames or not wav.getframerate() or size > len(data) or len(wav.readframes(frames)) != size:
                raise InboxError('WAV 为空或不完整')
    except (wave.Error, EOFError) as exc:
        raise InboxError('无效的 PCM WAV') from exc
    return data


def _store_voice(directory, data, rollback):
    folder, fd = directory
    target = folder / (uuid.uuid4().hex + '.wav')
    name = target if fd is None else target.name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=fd), 'wb') as out:
        rollback.callback(os.unlink, name, dir_fd=fd)
        out.write(data)
    return str(target)


class _Export:
    """给 import_records 提供同一份已散列的内存快照，不落地中间明文。"""
    suffix = '.jsonl'

    def __init__(self, data, suffix):
        self.data = data
        self.format = suffix
        self.voices = {}

    @contextmanager
    def open(self, **kwargs):
        with io.TextIOWrapper(io.BytesIO(self.data), **kwargs) as source:
            yield self._lines(source)

    def _lines(self, source):
        if self.format == '.csv':
            reader = csv.DictReader(source, strict=True)
            if not {'message_id', 'msg_uid'}.intersection(reader.fieldnames or ()):
                raise InboxError('CSV 缺少消息 ID 列')
            rows = reader
        elif self.format == '.jsonl':
            rows = (json.loads(line) for line in source if line.strip())
        else:
            rows = json.load(source)
            if isinstance(rows, dict):
                if 'messages' in rows or 'moments' in rows:
                    msgs = rows.get('messages', [])
                    moments = rows.get('moments', [])
                    if not isinstance(msgs, list) or not isinstance(moments, list):
                        raise InboxError('需要消息数组')
                    rows = [*msgs, *({**m, 'record_type': 'moment'} if isinstance(m, dict) else m for m in moments)]
                else:
                    rows = [rows]
            if not isinstance(rows, list):
                raise InboxError('需要消息数组')
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or None in row:
                raise InboxError('消息格式错误')
            if row.get('record_type') == 'moment' or bool(str(row.get('sns_uid') or row.get('moment_id') or '').strip()):
                yield json.dumps(row, ensure_ascii=False) + '\n'
                continue
            key = (str(row.get('contact_id') or row.get('wxid') or '').strip(),
                   str(row.get('message_id') or row.get('msg_uid') or '').strip())
            path = row.get('voice_path') or row.get('voice_wav_path') or row.get('voice_silk_path')
            if row.get('msg_type') == 'voice' or path:
                if row.get('content') is None:
                    row['content'] = ''
                if key not in seen:
                    self.voices.setdefault(key[0], {})[key[1]] = path
            seen.add(key)
            yield json.dumps(row, ensure_ascii=False) + '\n'


def _import_file(conn, home, inbox, path):
    if '\\' in path.name:
        raise InboxError('导出文件名不能包含反斜杠')
    data = _read_file(inbox, path.name)
    key = 'inbox:sha256:' + hashlib.sha256(data).hexdigest()
    voices = 0
    media = None
    with ExitStack() as handles, ExitStack() as rollback:
        with conn:
            # import_records 自行提交：先在同一事务内登记摘要，在它的回调内关联新语音。
            conn.execute('BEGIN IMMEDIATE')
            claim = conn.execute('INSERT OR IGNORE INTO sync_state(key,value,updated_at) VALUES (?,?,?)',
                                 (key, 'imported', crm_db.now_iso()))
            if not claim.rowcount:
                return None
            export = _Export(data, path.suffix.lower())
            previous = conn.execute('SELECT COALESCE(MAX(id),0) FROM messages').fetchone()[0]

            def refresh(db, wxid):
                nonlocal voices, media
                for uid, relative in export.voices.get(wxid, {}).items():
                    row = db.execute('SELECT id FROM messages WHERE wxid=? AND msg_uid=? AND id>?',
                                     (wxid, uid, previous)).fetchone()
                    if not row:
                        continue
                    data = _voice_data(inbox, relative)
                    if media is None:
                        media = handles.enter_context(_directory(home, ('media', 'voices'), create=True))
                    wav = _store_voice(media, data, rollback)
                    db.execute("UPDATE messages SET msg_type='voice',voice_wav_path=?,voice_transcribed=0 WHERE id=?",
                               (wav, row[0]))
                    voices += 1
                crm_db.refresh_contact_stats(db, wxid)

            result = crm_workflow.import_records(conn, export, refresh)
        rollback.pop_all()
    return result['inserted'], result['skipped'], voices, result.get('moments_inserted', 0)


def _error(exc):
    if isinstance(exc, InboxError):
        return str(exc)
    if isinstance(exc, FileNotFoundError):
        return '导出或语音文件不存在'
    if isinstance(exc, UnicodeError):
        return '需要 UTF-8 编码'
    if isinstance(exc, json.JSONDecodeError):
        return 'JSON 格式错误'
    if isinstance(exc, ValueError) and str(exc).startswith('第 '):
        return str(exc)
    return f'交接失败，请检查文件和目录（{type(exc).__name__}）'


def _scan(conn, home, root, result):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _directory(root) as (_, fd):
        names = os.listdir(root if fd is None else fd)
    for name in sorted(names):
        path = Path(name)
        if path.suffix.lower() not in ('.json', '.jsonl', '.csv'):
            continue
        result['files_seen'] += 1
        try:
            counts = _import_file(conn, home, root, path)
        except Exception as exc:
            result['files_failed'] += 1
            result['errors'].append(dict(file=name, error=_error(exc)))
            continue
        if counts is None:
            result['files_skipped'] += 1
        else:
            result['files_imported'] += 1
            for field, count in zip(('messages_inserted', 'messages_skipped', 'voices_imported', 'moments_imported'), counts):
                result[field] += count


def sync_inbox(db=None, inbox=None, days=None):
    """days 仅兼容旧调用；文件内容而非时间或文件名决定是否已交接。"""
    result = dict(success=False, coverage='partial', files_seen=0, files_imported=0, files_skipped=0,
                  files_failed=0, messages_inserted=0, messages_skipped=0, voices_imported=0, moments_imported=0, errors=[])
    try:
        db_path = crm_db.resolve_db_path(db)
        root = Path(inbox).expanduser().absolute() if inbox is not None else db_path.parent / 'inbox'
        with closing(crm_db.connect_db(db_path)) as conn:
            try:
                _scan(conn, db_path.parent, root, result)
            except Exception as exc:
                result['errors'].append(dict(file='', error=_error(exc)))
            coverage = 'partial' if result['errors'] else 'ok' if result['files_seen'] else 'empty'
            with conn:
                conn.execute("INSERT OR REPLACE INTO sync_state(key,value,updated_at) VALUES ('last_attempt_status',?,?)",
                             (coverage, crm_db.now_iso()))
            result.update(success=not result['errors'], coverage=coverage)
    except Exception as exc:
        result.update(success=False, coverage='partial')
        result['errors'].append(dict(file='', error=_error(exc)))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', help='CRM 数据库路径')
    parser.add_argument('--inbox', help='授权导出目录，默认数据库同级 inbox')
    parser.add_argument('--days', type=int, help='兼容参数，不过滤历史积压')
    result = sync_inbox(**vars(parser.parse_args(argv)))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['success'] else 1


if __name__ == '__main__':
    sys.exit(main())
