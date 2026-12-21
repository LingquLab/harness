#!/usr/bin/env python3
"""备份校验当前会话未发送消息后清理 outbox；不修改任务、回执、游标或执行记录。"""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
from pathlib import Path
import sqlite3
import uuid


def write_verified(path, data):
    with path.open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    restored = path.read_bytes()
    assert restored == data and sha256(restored).digest() == sha256(data).digest()


def recover(root, recovery_id, session):
    if not __debug__:
        raise RuntimeError('OPTIMIZED_PYTHON_NOT_SUPPORTED')
    assert isinstance(session, str) and str(uuid.UUID(session)) == session, 'INVALID_SESSION_UUID'
    assert isinstance(recovery_id, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}', recovery_id), 'INVALID_RECOVERY_ID'
    root = root.resolve()
    assert root.name == session, 'UNEXPECTED_SESSION_DIRECTORY'
    database = root / 'bridge.sqlite3'
    assert database.is_file(), 'SESSION_DATABASE_NOT_FOUND'
    folder = root / 'outbox-recovery'
    folder.mkdir(exist_ok=True)
    receipt = folder / (recovery_id + '.json')
    assert not receipt.exists(), 'RECOVERY_ALREADY_RECORDED_INSPECT_ONLY'
    connection = sqlite3.connect(database.as_uri() + '?mode=rw', uri=True, timeout=5, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA busy_timeout=5000')
        connection.execute('BEGIN IMMEDIATE')
        protocol = connection.execute("SELECT value FROM meta WHERE key='protocol'").fetchone()
        assert protocol and json.loads(protocol[0]) == 'cross-zone/v3', 'UNEXPECTED_STATE_PROTOCOL'
        columns = {row[1] for row in connection.execute('PRAGMA table_info(outbox)')}
        assert {'id', 'text', 'sent', 'created'} == columns, 'UNEXPECTED_OUTBOX_SCHEMA'
        counts = {table: connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                  for table in ('tasks', 'inbox', 'meta')}
        rows = [dict(row) for row in connection.execute(
            'SELECT rowid AS original_rowid,id,text,sent,created FROM outbox WHERE sent=0 ORDER BY rowid')]
        backup = folder / (recovery_id + '-pending-' + uuid.uuid4().hex + '.json')
        document = {'version': 1, 'session_id': session, 'table': 'outbox', 'selection': 'sent=0',
                    'utc': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'rows': rows}
        data = (json.dumps(document, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        write_verified(backup, data)
        assert json.loads(backup.read_bytes())['rows'] == rows, 'BACKUP_ROUNDTRIP_MISMATCH'
        checksum = sha256(data).hexdigest()
        write_verified(backup.with_suffix('.sha256'), (checksum + '\n').encode('ascii'))
        changed = connection.total_changes
        connection.executemany('DELETE FROM outbox WHERE id=? AND sent=0 AND text=? AND created=?',
                               [(row['id'], row['text'], row['created']) for row in rows])
        assert connection.total_changes - changed == len(rows), 'DELETE_COUNT_MISMATCH'
        pending = connection.execute('SELECT count(*) FROM outbox WHERE sent=0').fetchone()[0]
        assert pending == 0, 'PENDING_MESSAGES_REMAIN'
        assert counts == {table: connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                          for table in counts}, 'NON_OUTBOX_RECORD_COUNT_CHANGED'
        report = {'recovery': 'BACKUP_VERIFIED_AND_UNSENT_CLEARED', 'removed': len(rows),
                  'pending_after_transaction': pending, 'backup_verified': True,
                  'backup': str(backup.relative_to(root)), 'backup_sha256': checksum,
                  'execution_records_preserved': True, 'tests_started': False}
        # 收据写入成功后才提交数据库，提交失败仍保留完整备份，可据此恢复。
        write_verified(receipt, (json.dumps(report) + '\n').encode('utf-8'))
        connection.commit()
        return report
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--args-file', required=True, type=Path)
    options = json.loads(parser.parse_args().args_file.read_text())
    assert set(options) == {'session', 'recovery_id'}, 'INVALID_ARGUMENTS'
    report = recover(Path.cwd(), options['recovery_id'], options['session'])
    text = json.dumps(report, separators=(',', ':'))
    assert len(text.encode()) < 900
    print(text, flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'recovery': 'FAILED', 'error_type': type(exc).__name__, 'tests_started': False}))
        raise SystemExit(2)
