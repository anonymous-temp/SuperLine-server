"""Patient projection and durable edits for clauses in legacy memory records."""
import re
from hashlib import sha256

from .. import clock, db
from ..integrations.memory import _group, looks_like_one_off_request, looks_like_symptom, memory_sentences
from ..medical.patient_copy import plain_text
from . import memory_mirror as mirror
from .registry import ToolError


def _tables(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS memory_clauses (
        patient TEXT NOT NULL, line_id TEXT NOT NULL, text TEXT NOT NULL,
        forgotten INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
        PRIMARY KEY (patient, line_id))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS memory_suppressed (
        patient TEXT NOT NULL, message_id TEXT NOT NULL, PRIMARY KEY (patient, message_id))''')
    conn.execute('CREATE TABLE IF NOT EXISTS memory_preferences (patient TEXT PRIMARY KEY, enabled INTEGER NOT NULL)')
    return conn


def enabled(patient, conn=None):
    row = _tables(conn or db.connect()).execute('SELECT enabled FROM memory_preferences WHERE patient=?', (patient,)).fetchone()
    return row is None or bool(row['enabled'])


def set_enabled(patient, value):
    with db.tx() as conn:
        _tables(conn).execute('''INSERT INTO memory_preferences VALUES (?, ?)
            ON CONFLICT(patient) DO UPDATE SET enabled=excluded.enabled''', (patient, value))


def clear(conn, patient):
    _tables(conn).execute('DELETE FROM memory_clauses WHERE patient=?', (patient,))
    conn.execute('DELETE FROM memory_preferences WHERE patient=?', (patient,))
    conn.execute('DELETE FROM memory_suppressed WHERE patient=?', (patient,))


def suppress(patient, message_id):
    """Hide a line the platform has not finished writing: it stays hidden when the platform record appears."""
    with db.tx() as conn:
        _tables(conn).execute('INSERT OR IGNORE INTO memory_suppressed VALUES (?, ?)', (patient, message_id))


def _explicit(line):
    source = line.get('source') or {}
    return bool(line.get('remember_key') or line.get('pending') or
                re.search(r'记住|帮我记|别忘|记一下', source.get('text') or ''))


def _parts(line):
    text = line['text']
    explicit = _explicit(line)
    raw = memory_sentences(text)
    for statement in raw:
        if not explicit and (looks_like_one_off_request(statement) or looks_like_symptom(statement)):
            continue
        # An unchanged clause keeps its ID if another part of the record changes.
        suffix = sha256(statement.encode()).hexdigest()[:20]
        line_id = f"{line['line_id']}~{suffix}" if len(raw) > 1 else line['line_id']
        yield {**line, 'line_id': line_id, 'text': statement, 'explicit': explicit}


def preference_key(text):
    match = re.search(r'抽血|复诊|打针', text)
    if match and re.search(r'偏好|都约|一律|第一个号|喜欢|希望|想约|(?:以后|总是).{0,16}约', text):
        return match[0]
    return None


def _stamp(line):
    return line.get('updated_at') or line.get('created_at') or ''


def project(patient, snapshot, *, hidden=False):
    changes = {row['line_id']: row for row in _tables(db.connect()).execute(
        'SELECT * FROM memory_clauses WHERE patient=?', (patient,))}
    lines = []
    suppressed = {row['message_id'] for row in db.connect().execute(
        'SELECT message_id FROM memory_suppressed WHERE patient=?', (patient,))}
    for parent in mirror.active(snapshot):
        if parent.get('message_id') and parent['message_id'] in suppressed:
            continue
        for line in _parts(parent):
            change = changes.get(line['line_id'])
            if change:
                line.update(text=change['text'], updated_at=change['updated_at'], forgotten=bool(change['forgotten']))
            lines.append(line)
    lines.sort(key=lambda line: (_stamp(line), line['line_id']), reverse=True)
    # A forgotten latest preference still supersedes the previous one until explicitly restored.
    seen = {key: _stamp(line) for line in sorted(snapshot.get('forgotten', []), key=_stamp)
            if (key := preference_key(line['text']))}
    visible = []
    for line in lines:
        key = preference_key(line['text'])
        if key and key in seen and seen[key] >= _stamp(line) and not line.get('forgotten'):
            line.update(forgotten=True, superseded=True)
        if hidden or not line.get('forgotten'):
            visible.append(line)
        if key:
            seen[key] = max(seen.get(key, ''), _stamp(line))
    return visible


def public(lines):
    items = []
    for line in lines:
        source = line.get('source') or {}
        item = {'line_id': line['line_id'], 'text': line['text'], 'date': source.get('date') or _stamp(line)[:10] or None,
                'said': 'you' if line['explicit'] else 'chat', 'pending': bool(line.get('pending'))}
        if original := source.get('text'):
            item['original'] = plain_text(original)
        items.append(item)
    return items


def groups(patient, snapshot):
    return _group(project(patient, snapshot))


def choose(patient, line_id):
    snapshot = mirror.state(patient)['snapshot']
    line = next((item for item in project(patient, snapshot, hidden=True) if item['line_id'] == line_id), None)
    if not line or line.get('pending'):
        raise ToolError('not_found', '这条暂时找不到了，再打开看看。')
    return line


def change(patient, line_id, *, forgotten=None, text=None):
    line = choose(patient, line_id)
    is_forgotten = bool(line.get('forgotten'))
    if text is not None and is_forgotten:
        raise ToolError('not_found', '这条已经忘掉了。')
    with db.tx() as conn:
        _tables(conn).execute('''INSERT INTO memory_clauses VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(patient,line_id) DO UPDATE SET text=excluded.text,
            forgotten=excluded.forgotten, updated_at=excluded.updated_at''',
            (patient, line_id, text if text is not None else line['text'], bool(forgotten), clock.real.iso()))
    return {'line_id': line_id, 'restorable': True, 'already': text is None and bool(forgotten) == is_forgotten}
