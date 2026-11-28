import json
from dataclasses import dataclass

from console.dispatch import FixedOrder, load_order
from console.receipts import find_received_receipt, list_received_receipts, record_received_receipt
from console.shows import UnknownShow, load_show
from console.storage import console_transaction
from program.releases import load_release


class DuetConflict(ValueError):
    pass


@dataclass(frozen=True)
class Duet:
    duet_id: str
    device_id: str
    show_ids: tuple[str, ...]
    status: str


def initialize_duets(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS duets (
            duet_id TEXT PRIMARY KEY NOT NULL,
            device_id TEXT NOT NULL,
            show_ids TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('registered', 'pending_registration'))
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS duet_members (
            show_id TEXT PRIMARY KEY NOT NULL REFERENCES shows(show_id),
            duet_id TEXT NOT NULL REFERENCES duets(duet_id)
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS duet_order_state (
            show_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            cue_id TEXT NOT NULL,
            requested_slot_id INTEGER,
            decision TEXT NOT NULL CHECK (decision IN ('pending', 'accepted', 'rejected')),
            message TEXT,
            start_beat INTEGER,
            PRIMARY KEY (show_id, order_id),
            FOREIGN KEY (show_id, order_id) REFERENCES orders(show_id, order_id)
        )
    ''')


def _from_row(row) -> Duet:
    return Duet(row['duet_id'], row['device_id'], tuple(json.loads(row['show_ids'])), row['status'])


def load_duet(db, duet_id: str) -> Duet | None:
    row = db.execute('SELECT * FROM duets WHERE duet_id = ?', (duet_id,)).fetchone()
    return _from_row(row) if row is not None else None


def duet_for_show(db, show_id: str) -> Duet | None:
    row = db.execute('''
        SELECT duets.* FROM duets JOIN duet_members ON duets.duet_id = duet_members.duet_id
        WHERE duet_members.show_id = ?
    ''', (show_id,)).fetchone()
    return _from_row(row) if row is not None else None


def encode_duet(duet: Duet) -> dict:
    return {'duet_id': duet.duet_id, 'device_id': duet.device_id,
            'show_ids': list(duet.show_ids), 'status': duet.status}


def _eligible(db, show, device_id):
    if show.installation is None:
        raise DuetConflict(f'show {show.show_id} is not installed')
    if show.device_id != device_id:
        raise DuetConflict(f'show {show.show_id} is loaded on another device')
    release = load_release(db, show.release_id)
    if release is None or len(release.cues) != 1:
        raise DuetConflict(f'show {show.show_id} does not carry exactly one cue')
    claimed = db.execute('SELECT 1 FROM orders WHERE show_id = ? LIMIT 1',
                         (show.show_id,)).fetchone()
    if claimed is not None:
        raise DuetConflict(f'show {show.show_id} has already dispatched an order')


def prepare_duet(db, duet_id: str, device_id: str, show_ids: tuple[str, ...]) -> Duet:
    """Bind a duet locally, returning it in pending_registration state."""
    existing = load_duet(db, duet_id)
    if existing is not None:
        if existing.device_id != device_id or existing.show_ids != show_ids:
            raise DuetConflict('duet_id is already bound to other parameters')
        return existing

    for show_id in show_ids:
        member = duet_for_show(db, show_id)
        if member is not None:
            raise DuetConflict(f'show {show_id} already belongs to a duet')
        _eligible(db, load_show(db, show_id), device_id)

    db.execute('INSERT INTO duets (duet_id, device_id, show_ids, status) VALUES (?, ?, ?, ?)',
               (duet_id, device_id, json.dumps(list(show_ids), ensure_ascii=False),
                'pending_registration'))
    for show_id in show_ids:
        db.execute('INSERT INTO duet_members (show_id, duet_id) VALUES (?, ?)', (show_id, duet_id))
    return load_duet(db, duet_id)


def confirm_duet(db, duet_id: str, proof) -> Duet:
    duet = load_duet(db, duet_id)
    if (duet is None or not isinstance(proof, dict) or proof.get('status') != 'registered'
            or proof.get('duet_id') != duet.duet_id or proof.get('device_id') != duet.device_id
            or proof.get('show_ids') != list(duet.show_ids)):
        raise DuetConflict('device did not confirm this duet registration')
    db.execute("UPDATE duets SET status = 'registered' "
               "WHERE duet_id = ? AND status = 'pending_registration'", (duet_id,))
    return load_duet(db, duet_id)


def discard_duet(db, duet_id: str) -> None:
    db.execute('DELETE FROM duet_members WHERE duet_id = ?', (duet_id,))
    db.execute("DELETE FROM duets WHERE duet_id = ? AND status = 'pending_registration'",
               (duet_id,))


def _state(db, show_id, order_id):
    return db.execute('SELECT * FROM duet_order_state WHERE show_id = ? AND order_id = ?',
                      (show_id, order_id)).fetchone()


def prepare_duet_order(db, show_id: str, order_id: str, cue_id: str,
                       requested_slot_id: int | None
                       ) -> tuple[FixedOrder, str, int | None, str | None]:
    duet = duet_for_show(db, show_id)
    if duet is None:
        raise DuetConflict('show does not belong to a duet')
    if duet.status != 'registered':
        raise DuetConflict('the duet registration is not confirmed yet')
    show = load_show(db, show_id)
    if show.installation is None:
        raise DuetConflict('the device installation has not been confirmed')

    state = _state(db, show_id, order_id)
    if state is not None:
        if (state['cue_id'], state['requested_slot_id']) != (cue_id, requested_slot_id):
            raise DuetConflict('order_id is already bound to other parameters')
        order = load_order(db, show_id, order_id)
        return order, state['decision'], state['start_beat'], state['message']

    release = load_release(db, show.release_id)
    cue = release.cue_for(cue_id, requested_slot_id)
    if cue is None:
        raise DuetConflict('cue is absent or needs a matching slot_id in this release')
    claimed = db.execute('SELECT 1 FROM orders WHERE show_id = ? AND slot_id = ?',
                         (show_id, cue.slot_id)).fetchone()
    if claimed is not None:
        raise DuetConflict('the frozen slot already has an order')
    db.execute('''
        INSERT INTO orders (show_id, order_id, cue_id, slot_id, requested_slot_id)
        VALUES (?, ?, ?, ?, ?)
    ''', (show_id, order_id, cue_id, cue.slot_id, requested_slot_id))
    db.execute('''
        INSERT INTO duet_order_state (show_id, order_id, cue_id, requested_slot_id, decision)
        VALUES (?, ?, ?, ?, 'pending')
    ''', (show_id, order_id, cue_id, requested_slot_id))
    return load_order(db, show_id, order_id), 'pending', None, None


def decide_duet_order(db, order: FixedOrder, decision: str, message: str | None,
                      start_beat: int | None) -> None:
    db.execute('''
        UPDATE duet_order_state SET decision = ?, message = ?, start_beat = ?
        WHERE show_id = ? AND order_id = ?
    ''', (decision, message, start_beat, order.show_id, order.order_id))
    if decision == 'accepted':
        db.execute('UPDATE orders SET handed_off = 1 WHERE show_id = ? AND order_id = ?',
                   (order.show_id, order.order_id))


def _assert_duet_evidence(duet: Duet, release, order: FixedOrder, cue, evidence):
    from console.dispatch import DispatchConflict

    if not isinstance(evidence, dict):
        raise DuetConflict('device receipt is not an object')
    beats = evidence.get('beats')
    expected_keys = {'show_id', 'order_id', 'release_id', 'codebook_id', 'slot_id', 'cue_id',
                     'decoded_cue_id', 'formed_at', 'beats', 'duet_id'}
    if set(evidence) != expected_keys or not isinstance(beats, list):
        raise DuetConflict('device receipt does not carry the duet evidence fields')
    origin = {
        'show_id': order.show_id,
        'order_id': order.order_id,
        'release_id': release.release_id,
        'codebook_id': release.codebook.codebook_id,
        'slot_id': cue.slot_id,
        'cue_id': cue.cue_id,
        'decoded_cue_id': cue.cue_id,
        'duet_id': duet.duet_id,
    }
    if any(evidence.get(key) != value for key, value in origin.items()):
        raise DuetConflict('device receipt does not match this frozen duet order')
    if len(beats) != len(cue.code):
        raise DuetConflict('device receipt does not carry the whole code')
    for offset, part in enumerate(beats):
        if not isinstance(part, dict) or set(part) != {'beat', 'vibration', 'vibration_id'}:
            raise DuetConflict('device receipt beat is malformed')
        if type(part['beat']) is not int or type(part['vibration_id']) is not str \
                or not part['vibration_id']:
            raise DuetConflict('device receipt beat lacks an actual vibration identity')
        if part['vibration'] != cue.code[offset]:
            raise DuetConflict('device receipt vibration does not match the frozen code')
    numbers = [part['beat'] for part in beats]
    if numbers != list(range(numbers[0], numbers[0] + len(numbers))):
        raise DuetConflict('device receipt beats are not continuous')
    if numbers[0] < cue.window.start or numbers[-1] > cue.window.end:
        raise DuetConflict('device receipt beats leave the frozen window')
    if evidence.get('formed_at') != numbers[-1]:
        raise DuetConflict('device receipt formed_at is not the final beat')
    if not beats:
        raise DuetConflict('device receipt is empty')


def _assert_shared_beats(db, duet: Duet, order: FixedOrder, evidence) -> None:
    others = [show_id for show_id in duet.show_ids if show_id != order.show_id]
    for show_id in others:
        for received in list_received_receipts(db, show_id):
            for theirs in received.evidence.get('beats', []):
                for ours in evidence['beats']:
                    if theirs.get('beat') != ours['beat']:
                        continue
                    if (theirs.get('vibration_id') != ours['vibration_id']
                            or theirs.get('vibration') != ours['vibration']):
                        raise DuetConflict(
                            'the shared beat contradicts an already reconciled vibration')
                # Same beat number and same identity: the two receipts share one vibration.


def reconcile_duet_order(db, show_id: str, order_id: str, fetch_first_receipt):
    from console.reconciliation import UnknownOrder

    duet = duet_for_show(db, show_id)
    show = load_show(db, show_id)
    order = load_order(db, show_id, order_id)
    if order is None or duet is None:
        raise UnknownOrder('unknown duet order')
    cached = find_received_receipt(db, show_id, order_id)
    if cached is not None:
        return cached
    evidence = fetch_first_receipt(show_id, order_id)
    if evidence is None:
        return find_received_receipt(db, show_id, order_id)
    release = load_release(db, show.release_id)
    cue = release.cue_for(order.cue_id, order.slot_id)
    _assert_duet_evidence(duet, release, order, cue, evidence)
    _assert_shared_beats(db, duet, order, evidence)
    with console_transaction(db):
        return record_received_receipt(db, order, evidence)
