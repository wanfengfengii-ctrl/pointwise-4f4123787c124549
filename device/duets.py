import json
from dataclasses import dataclass
from itertools import product

from codebook.decoding import decode_fixed_sequence
from device.install import UnknownInstallation, load_installation
from device.storage import device_transaction
from program.model import ScheduledCue


class DuetConflict(ValueError):
    pass


class UnknownDuet(LookupError):
    pass


@dataclass(frozen=True)
class Duet:
    duet_id: str
    device_id: str
    show_ids: tuple[str, ...]


@dataclass(frozen=True)
class PlannedOrder:
    show_id: str
    order_id: str
    cue: ScheduledCue
    start_beat: int | None

    @property
    def end_beat(self):
        return self.start_beat + len(self.cue.code) - 1


def initialize_duets(db):
    db.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS duets (
            duet_id TEXT PRIMARY KEY NOT NULL,
            device_id TEXT NOT NULL,
            show_ids TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('registered'))
        );
        CREATE TABLE IF NOT EXISTS duet_members (
            show_id TEXT PRIMARY KEY NOT NULL REFERENCES installations(show_id),
            duet_id TEXT NOT NULL REFERENCES duets(duet_id)
        );
        CREATE TABLE IF NOT EXISTS duet_beats (
            duet_id TEXT PRIMARY KEY NOT NULL REFERENCES duets(duet_id),
            current_beat INTEGER NOT NULL DEFAULT 0 CHECK (current_beat >= 0)
        );
        CREATE TABLE IF NOT EXISTS duet_decisions (
            duet_id TEXT NOT NULL,
            show_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            cue_id TEXT NOT NULL,
            slot_id INTEGER NOT NULL,
            decision TEXT NOT NULL CHECK (decision IN ('accepted', 'rejected')),
            message TEXT,
            PRIMARY KEY (duet_id, show_id, order_id)
        );
        CREATE TABLE IF NOT EXISTS duet_orders (
            duet_id TEXT NOT NULL,
            show_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            cue_id TEXT NOT NULL,
            slot_id INTEGER NOT NULL,
            start_beat INTEGER NOT NULL,
            PRIMARY KEY (duet_id, show_id),
            UNIQUE (duet_id, show_id, order_id)
        );
        CREATE TABLE IF NOT EXISTS duet_ticks (
            duet_id TEXT NOT NULL REFERENCES duets(duet_id),
            beat INTEGER NOT NULL CHECK (beat > 0),
            vibration TEXT CHECK (vibration IN ('S', 'L')),
            vibration_id TEXT,
            CHECK ((vibration IS NULL) = (vibration_id IS NULL)),
            PRIMARY KEY (duet_id, beat)
        );
        CREATE TABLE IF NOT EXISTS duet_owners (
            duet_id TEXT NOT NULL,
            beat INTEGER NOT NULL,
            show_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            PRIMARY KEY (duet_id, beat, show_id)
        );
        CREATE TABLE IF NOT EXISTS duet_receipts (
            duet_id TEXT NOT NULL,
            show_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            formed_at INTEGER NOT NULL,
            evidence TEXT NOT NULL,
            PRIMARY KEY (duet_id, show_id, order_id)
        );
        COMMIT;
    ''')


def load_duet(db, duet_id: str) -> Duet:
    row = db.execute('SELECT * FROM duets WHERE duet_id = ?', (duet_id,)).fetchone()
    if row is None:
        raise UnknownDuet('unknown duet')
    return Duet(row['duet_id'], row['device_id'], tuple(json.loads(row['show_ids'])))


def duet_for_show(db, show_id: str) -> str | None:
    row = db.execute('SELECT duet_id FROM duet_members WHERE show_id = ?', (show_id,)).fetchone()
    return row['duet_id'] if row is not None else None


def current_beat(db, duet_id: str) -> int:
    row = db.execute('SELECT current_beat FROM duet_beats WHERE duet_id = ?', (duet_id,)).fetchone()
    return row['current_beat'] if row is not None else 0


def register_duet(db, duet_id: str, device_id: str, show_ids) -> dict:
    if not isinstance(show_ids, list) or len(show_ids) != 2 or any(
            not isinstance(show_id, str) or not show_id.strip() for show_id in show_ids):
        raise DuetConflict('a duet needs two distinct nonempty show ids')
    if show_ids[0] == show_ids[1]:
        raise DuetConflict('a duet needs two distinct show ids')

    existing = db.execute('SELECT * FROM duets WHERE duet_id = ?', (duet_id,)).fetchone()
    if existing is not None:
        duet = load_duet(db, duet_id)
        if duet.device_id != device_id or duet.show_ids != tuple(show_ids):
            raise DuetConflict('duet_id is already bound to other parameters')
        return _duet_reply(duet)

    with device_transaction(db):
        loaded = []
        for show_id in show_ids:
            show = load_installation(db, show_id)
            if show.receipt.device_id != device_id:
                raise DuetConflict(f'show {show_id} is installed on another device')
            if len(show.release.cues) != 1:
                raise DuetConflict(f'show {show_id} does not carry exactly one cue')
            if show.current_beat != 0:
                raise DuetConflict(f'show {show_id} has already advanced beats')
            dispatched = db.execute('SELECT 1 FROM fixed_orders WHERE show_id = ? LIMIT 1',
                                    (show_id,)).fetchone()
            if dispatched is not None:
                raise DuetConflict(f'show {show_id} has already dispatched an order')
            member = db.execute('SELECT duet_id FROM duet_members WHERE show_id = ?',
                                (show_id,)).fetchone()
            if member is not None:
                raise DuetConflict(f'show {show_id} already belongs to a duet')
            loaded.append(show)
        db.execute('INSERT INTO duets (duet_id, device_id, show_ids, status) VALUES (?, ?, ?, ?)',
                   (duet_id, device_id, json.dumps(list(show_ids), ensure_ascii=False), 'registered'))
        db.execute('INSERT INTO duet_beats (duet_id, current_beat) VALUES (?, 0)', (duet_id,))
        for show_id in show_ids:
            db.execute('INSERT INTO duet_members (show_id, duet_id) VALUES (?, ?)',
                       (show_id, duet_id))
    return _duet_reply(load_duet(db, duet_id))


def _duet_reply(duet: Duet) -> dict:
    return {'duet_id': duet.duet_id, 'device_id': duet.device_id,
            'show_ids': list(duet.show_ids), 'status': 'registered'}


def _accepted_reply(duet_id: str, order: PlannedOrder) -> dict:
    return {'duet_id': duet_id, 'show_id': order.show_id, 'order_id': order.order_id,
            'cue_id': order.cue.cue_id, 'slot_id': order.cue.slot_id,
            'start_beat': order.start_beat, 'status': 'accepted'}


def _existing_orders(db, duet_id: str) -> dict:
    rows = db.execute('SELECT * FROM duet_orders WHERE duet_id = ?', (duet_id,))
    plans = {}
    for row in rows:
        show = load_installation(db, row['show_id'])
        cue = show.release.cue_for(row['cue_id'], row['slot_id'])
        if cue is None:
            raise DuetConflict('a scheduled order no longer identifies a frozen slot')
        plans[row['show_id']] = PlannedOrder(row['show_id'], row['order_id'], cue, row['start_beat'])
    return plans


def _domain(cue: ScheduledCue, current: int) -> list[int]:
    lowest = max(1, cue.window.start, current + 1)
    highest = cue.window.end - len(cue.code) + 1
    return list(range(lowest, highest + 1))


def _overlaps_conflict(left: PlannedOrder, right: PlannedOrder) -> bool:
    for beat in range(max(left.start_beat, right.start_beat),
                      min(left.end_beat, right.end_beat) + 1):
        if left.cue.code[beat - left.start_beat] != right.cue.code[beat - right.start_beat]:
            return True
    return False


def _solve(duet: Duet, plans: dict, current: int) -> dict | None:
    """Choose starts for every planned order so shared beats vibrate alike."""
    if not plans:
        return {}
    domains, show_ids = [], []
    for show_id in duet.show_ids:
        plan = plans.get(show_id)
        if plan is None:
            continue
        if plan.start_beat is not None and plan.start_beat <= current:
            domain = [plan.start_beat]
        else:
            domain = _domain(plan.cue, current)
        if not domain:
            return None
        domains.append(domain)
        show_ids.append(show_id)
    for starts in product(*domains):
        spans = {show_id: PlannedOrder(plans[show_id].show_id, plans[show_id].order_id,
                                       plans[show_id].cue, start)
                 for show_id, start in zip(show_ids, starts)}
        if all(not _overlaps_conflict(spans[a], spans[b])
               for i, a in enumerate(show_ids) for b in show_ids[i + 1:]):
            return {show_id: span.start_beat for show_id, span in spans.items()}
    return None


def submit_duet_order(db, duet_id: str, show_id: str, release_id: int, order_id: str,
                      cue_id: str, slot_id: int) -> dict:
    duet = load_duet(db, duet_id)
    if show_id not in duet.show_ids:
        raise DuetConflict('show is not a member of this duet')
    show = load_installation(db, show_id)
    if release_id != show.release.release_id:
        raise DuetConflict('order refers to a different release')
    cue = show.release.cue_for(cue_id, slot_id)
    if cue is None:
        raise DuetConflict('order does not identify a frozen slot')

    with device_transaction(db):
        prior = db.execute('''
            SELECT cue_id, slot_id, decision, message FROM duet_decisions
            WHERE duet_id = ? AND show_id = ? AND order_id = ?
        ''', (duet_id, show_id, order_id)).fetchone()
        if prior is not None:
            if (prior['cue_id'], prior['slot_id']) != (cue_id, slot_id):
                raise DuetConflict('order_id is already bound to other parameters')
            if prior['decision'] == 'rejected':
                raise DuetConflict(prior['message'] or 'the duet rejected this order')
            row = db.execute('''SELECT start_beat FROM duet_orders
                                WHERE duet_id = ? AND show_id = ? AND order_id = ?''',
                             (duet_id, show_id, order_id)).fetchone()
            return _accepted_reply(duet_id, PlannedOrder(show_id, order_id, cue, row['start_beat']))

        other = db.execute('''SELECT order_id FROM duet_orders
                              WHERE duet_id = ? AND show_id = ?''',
                           (duet_id, show_id)).fetchone()
        if other is not None:
            raise DuetConflict('this show already has a scheduled duet order')

        current = current_beat(db, duet_id)
        plans = _existing_orders(db, duet_id)
        plans[show_id] = PlannedOrder(show_id, order_id, cue, None)
        solution = _solve(load_duet(db, duet_id), plans, current)
        if solution is None:
            message = 'no shared arrangement fits the new order and every existing promise'
            db.execute('''INSERT INTO duet_decisions
                          (duet_id, show_id, order_id, cue_id, slot_id, decision, message)
                          VALUES (?, ?, ?, ?, ?, 'rejected', ?)''',
                       (duet_id, show_id, order_id, cue_id, slot_id, message))
            raise DuetConflict(message)

        for member_id, start_beat in solution.items():
            db.execute('''
                INSERT INTO duet_orders (duet_id, show_id, order_id, cue_id, slot_id, start_beat)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (duet_id, show_id) DO UPDATE SET start_beat = excluded.start_beat
            ''', (duet_id, member_id, plans[member_id].order_id, plans[member_id].cue.cue_id,
                  plans[member_id].cue.slot_id, start_beat))
        db.execute('''INSERT INTO duet_decisions
                      (duet_id, show_id, order_id, cue_id, slot_id, decision, message)
                      VALUES (?, ?, ?, ?, ?, 'accepted', NULL)''',
                   (duet_id, show_id, order_id, cue_id, slot_id))
        return _accepted_reply(duet_id, PlannedOrder(show_id, order_id, cue, solution[show_id]))


def _active_orders(db, duet: Duet, beat: int) -> list[PlannedOrder]:
    active = []
    for row in db.execute('SELECT * FROM duet_orders WHERE duet_id = ?', (duet.duet_id,)):
        show = load_installation(db, row['show_id'])
        cue = show.release.cue_for(row['cue_id'], row['slot_id'])
        plan = PlannedOrder(row['show_id'], row['order_id'], cue, row['start_beat'])
        if plan.start_beat <= beat <= plan.end_beat:
            active.append(plan)
    position = {show_id: index for index, show_id in enumerate(duet.show_ids)}
    return sorted(active, key=lambda plan: position[plan.show_id])


def _owners(db, duet_id: str, beat: int, duet: Duet) -> list[dict]:
    rows = db.execute('SELECT show_id, order_id FROM duet_owners WHERE duet_id = ? AND beat = ?',
                      (duet_id, beat)).fetchall()
    position = {show_id: index for index, show_id in enumerate(duet.show_ids)}
    ordered = sorted(rows, key=lambda row: position.get(row['show_id'], len(position)))
    return [{'show_id': row['show_id'], 'order_id': row['order_id']} for row in ordered]


def _tick_reply(duet: Duet, beat: int, vibration, vibration_id, owners) -> dict:
    return {'duet_id': duet.duet_id, 'beat': beat, 'vibration': vibration,
            'vibration_id': vibration_id, 'owners': owners}


def _record_receipt(db, duet: Duet, plan: PlannedOrder) -> None:
    existing = db.execute('''SELECT 1 FROM duet_receipts
                             WHERE duet_id = ? AND show_id = ? AND order_id = ?''',
                          (duet.duet_id, plan.show_id, plan.order_id)).fetchone()
    if existing is not None:
        return
    rows = db.execute('''SELECT beat, vibration, vibration_id FROM duet_ticks
                         WHERE duet_id = ? AND beat BETWEEN ? AND ? ORDER BY beat''',
                      (duet.duet_id, plan.start_beat, plan.end_beat)).fetchall()
    beats = [{'beat': row['beat'], 'vibration': row['vibration'],
              'vibration_id': row['vibration_id']} for row in rows]
    install = load_installation(db, plan.show_id)
    codebook = install.release.codebook
    decoded = decode_fixed_sequence(codebook, [beat['vibration'] for beat in beats])
    evidence = {
        'show_id': plan.show_id,
        'order_id': plan.order_id,
        'release_id': install.release.release_id,
        'codebook_id': codebook.codebook_id,
        'slot_id': plan.cue.slot_id,
        'cue_id': plan.cue.cue_id,
        'decoded_cue_id': decoded,
        'formed_at': plan.end_beat,
        'beats': beats,
        'duet_id': duet.duet_id,
    }
    db.execute('''INSERT INTO duet_receipts (duet_id, show_id, order_id, formed_at, evidence)
                  VALUES (?, ?, ?, ?, ?)''',
               (duet.duet_id, plan.show_id, plan.order_id, plan.end_beat,
                json.dumps(evidence, ensure_ascii=False)))


def advance_duet_tick(db, duet_id: str, beat: int) -> dict:
    duet = load_duet(db, duet_id)
    with device_transaction(db):
        current = current_beat(db, duet_id)
        if beat <= current:
            row = db.execute('SELECT vibration, vibration_id FROM duet_ticks WHERE duet_id = ? AND beat = ?',
                             (duet_id, beat)).fetchone()
            if row is None:
                raise DuetConflict('advanced beat is missing from the duet ledger')
            return _tick_reply(duet, beat, row['vibration'], row['vibration_id'],
                               _owners(db, duet_id, beat, duet))
        if beat != current + 1:
            raise DuetConflict(f'expected beat {current + 1}')

        active = _active_orders(db, duet, beat)
        symbols = {plan.cue.code[beat - plan.start_beat] for plan in active}
        if len(symbols) > 1:
            raise DuetConflict('the shared beat asks for different vibrations')
        vibration = symbols.pop() if symbols else None
        if vibration is None:
            vibration_id = None
        else:
            emitted = db.execute('''SELECT COUNT(*) FROM duet_ticks
                                    WHERE duet_id = ? AND vibration_id IS NOT NULL''',
                                 (duet_id,)).fetchone()[0]
            vibration_id = f'v{emitted + 1}'
        db.execute('INSERT INTO duet_ticks (duet_id, beat, vibration, vibration_id) VALUES (?, ?, ?, ?)',
                   (duet_id, beat, vibration, vibration_id))
        for plan in active:
            db.execute('INSERT INTO duet_owners (duet_id, beat, show_id, order_id) VALUES (?, ?, ?, ?)',
                       (duet_id, beat, plan.show_id, plan.order_id))
        db.execute('UPDATE duet_beats SET current_beat = ? WHERE duet_id = ?', (beat, duet_id))
        for plan in active:
            if beat == plan.end_beat:
                _record_receipt(db, duet, plan)
        return _tick_reply(duet, beat, vibration, vibration_id,
                           [{'show_id': plan.show_id, 'order_id': plan.order_id} for plan in active])


def find_duet_receipt(db, show_id: str, order_id: str) -> dict | None:
    row = db.execute('''SELECT evidence FROM duet_receipts
                        WHERE show_id = ? AND order_id = ?''', (show_id, order_id)).fetchone()
    return json.loads(row['evidence']) if row is not None else None
