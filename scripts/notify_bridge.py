"""Local notification handoff; contains no messaging service or network sender."""
import argparse
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone, timedelta


def connect(data_dir):
    path = Path(data_dir) / 'history.sqlite3'
    if not path.is_file():
        raise ValueError('Collection history does not exist for this task')
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    return db


def pending(data_dir, limit=100):
    with connect(data_dir) as db:
        rows = db.execute("SELECT * FROM outbox WHERE status IN ('pending','needs_review') ORDER BY created_at,id LIMIT ?", (max(1, min(int(limit), 500)),)).fetchall()
    return {'events': [dict(id=r['id'], idempotency_key=r['id'], created_at=r['created_at'],
                            event_type=r['event_type'], status=r['status'],
                            payload=json.loads(r['payload_json'])) for r in rows],
            'delivery_status': 'not_sent_by_this_adapter'}


def resolve(data_dir, event_id, outcome, evidence):
    if outcome not in {'approved', 'ignored', 'sent'} or not evidence.strip():
        raise ValueError('Require approved/ignored/sent and nonempty review reason or delivery receipt')
    with connect(data_dir) as db:
        db.execute('CREATE TABLE IF NOT EXISTS notification_receipts(event_id TEXT, outcome TEXT, evidence TEXT, recorded_at TEXT)')
        row = db.execute('SELECT status FROM outbox WHERE id=?', (event_id,)).fetchone()
        if not row:
            raise ValueError('Unknown event ID')
        status = row['status']
        if status in {'sent', 'ignored'}:
            if status == outcome:
                return {'event_id': event_id, 'status': status, 'already_resolved': True}
            raise ValueError('Cannot reopen a resolved event')
        if outcome == 'sent' and status == 'needs_review':
            raise ValueError('Change candidate needs substantive-change review before delivery acknowledgment')
        target = 'pending' if outcome == 'approved' else outcome
        db.execute('UPDATE outbox SET status=? WHERE id=?', (target, event_id))
        db.execute('INSERT INTO notification_receipts VALUES(?,?,?,?)',
                   (event_id, outcome, evidence, datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')))
    return {'event_id': event_id, 'status': target, 'evidence_recorded': True,
            'note': 'This records the caller-provided evidence; it does not send or independently verify delivery.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['pending','resolve'])
    parser.add_argument('--data-dir', required=True)
    parser.add_argument('--event-id')
    parser.add_argument('--outcome', choices=['approved','ignored','sent'])
    parser.add_argument('--evidence', default='')
    args = parser.parse_args()
    try:
        result = pending(args.data_dir) if args.action == 'pending' else resolve(args.data_dir, args.event_id, args.outcome, args.evidence)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'error': str(exc)}, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
