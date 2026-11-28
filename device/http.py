import argparse
from contextlib import closing
from dataclasses import asdict
from http.server import ThreadingHTTPServer

from device.clock import TickConflict, accept_fixed_order, advance_tick
from device.duets import (DuetConflict, UnknownDuet, advance_duet_tick, duet_for_show,
                          find_duet_receipt, register_duet, submit_duet_order)
from device.install import InstallationConflict, UnknownInstallation, install_release
from device.receipts import find_first_receipt
from device.storage import initialize_device_database, open_device_database
from program.releases import decode_release_snapshot
from transport import ApiError, JsonHandler, identifier, positive_integer


class DeviceRequestHandler(JsonHandler):
    def route(self, method, segments, body):
        try:
            with closing(open_device_database(self.server.database_path)) as db:
                if method == 'POST' and segments == ('device', 'duets'):
                    duet_id = identifier(body.get('duet_id'), 'duet_id')
                    device_id = identifier(body.get('device_id'), 'device_id')
                    show_ids = body.get('show_ids')
                    if not isinstance(show_ids, list) or not all(
                            isinstance(show_id, str) and show_id.strip() for show_id in show_ids):
                        raise ApiError(422, 'invalid_field',
                                       'show_ids must be a list of nonempty strings')
                    if device_id != self.server.device_id:
                        raise DuetConflict('duet is addressed to another device')
                    return 200, register_duet(db, duet_id, device_id, show_ids)
                if (method == 'POST' and len(segments) == 4 and segments[:2] == ('device', 'duets')
                        and segments[3] == 'ticks'):
                    duet_id = identifier(segments[2], 'duet_id')
                    beat = positive_integer(body.get('beat'), 'beat')
                    return 200, advance_duet_tick(db, duet_id, beat)
                if len(segments) < 4 or segments[:2] != ('device', 'shows'):
                    return super().route(method, segments, body)
                show_id = identifier(segments[2], 'show_id')
                action = segments[3:]
                duet_id = duet_for_show(db, show_id)
                if method == 'POST' and action == ('install',):
                    return 200, asdict(self._install(db, show_id, body))
                if method == 'POST' and action == ('orders',):
                    release_id = positive_integer(body.get('release_id'), 'release_id')
                    order_id = identifier(body.get('order_id'), 'order_id')
                    cue_id = identifier(body.get('cue_id'), 'cue_id')
                    slot_id = positive_integer(body.get('slot_id'), 'slot_id')
                    if duet_id is not None:
                        return 200, submit_duet_order(db, duet_id, show_id, release_id,
                                                      order_id, cue_id, slot_id)
                    return 200, accept_fixed_order(db, show_id, release_id, order_id, cue_id,
                                                   slot_id)
                if method == 'POST' and action == ('ticks',):
                    if duet_id is not None:
                        raise DuetConflict('duet members advance only through the shared clock')
                    beat = positive_integer(body.get('beat'), 'beat')
                    return 200, asdict(advance_tick(db, show_id, beat))
                if method == 'GET' and len(action) == 2 and action[0] == 'receipts':
                    order_id = identifier(action[1], 'order_id')
                    if duet_id is not None:
                        receipt = find_duet_receipt(db, show_id, order_id)
                    else:
                        found = find_first_receipt(db, show_id, order_id)
                        receipt = asdict(found) if found is not None else None
                    if receipt is None:
                        raise ApiError(404, 'receipt_not_found',
                                       'there is no first receipt for this order')
                    return 200, receipt
        except (InstallationConflict, TickConflict, DuetConflict) as error:
            raise ApiError(409, 'conflict', str(error)) from error
        except UnknownInstallation as error:
            raise ApiError(404, 'not_installed', str(error)) from error
        except UnknownDuet as error:
            raise ApiError(404, 'not_found', str(error)) from error
        return super().route(method, segments, body)

    def _install(self, db, show_id, body):
        device_id = identifier(body.get('device_id'), 'device_id')
        if device_id != self.server.device_id:
            raise InstallationConflict('release was addressed to another device')
        try:
            release = decode_release_snapshot(body['release'])
            return install_release(db, show_id, device_id, release)
        except InstallationConflict:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError(422, 'invalid_release_snapshot', 'invalid frozen release snapshot') from error


def serve_device(database_path, port=8766, device_id='pad-1'):
    device_id = identifier(device_id, 'device_id')
    with closing(open_device_database(database_path)) as db:
        initialize_device_database(db)
    server = ThreadingHTTPServer(('127.0.0.1', port), DeviceRequestHandler)
    server.database_path = database_path
    server.device_id = device_id
    return server


def main():
    parser = argparse.ArgumentParser(description='Fixed haptic cue device')
    parser.add_argument('--db', required=True)
    parser.add_argument('--port', type=int, default=8766)
    parser.add_argument('--device-id', default='pad-1')
    args = parser.parse_args()
    with serve_device(args.db, args.port, args.device_id) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


if __name__ == '__main__':
    main()
