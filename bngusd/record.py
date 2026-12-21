# Headless recorder: python bngusd/record.py --capture-fps 1000 --out takes/
# Recording starts with the first sync and is saved on Ctrl+C.

import argparse
import functools
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bnglink
from bnglink import settings
from bngusd.recorder import UsdRecorder

IDLE_INTERVAL = 0.001


def log(message):
    print(f'BNGLink USD recorder: {message}', flush=True)


def on_init(session, init):
    session.confirm_ready(init['vehicle_id'])
    log(f'vehicle {init["vehicle_id"]} ready')


def on_sync(recorder, out_dir, capture_fps, _session, _syncs):
    if not recorder.active:
        recorder.start(out_dir, capture_fps)


def main():
    parser = argparse.ArgumentParser(description='Record a BNGLink stream to USDZ.')
    parser.add_argument('--out', default='.', help='Output directory or .usdz file')
    parser.add_argument('--capture-fps', type=float, default=1000.0,
                        help='Time base the take is sampled on; playback fps is chosen at import')
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument('--advanced', action='store_true', help='Use manual BeamNG and receiver IP/port settings')
    mode_group.add_argument('--discovery', action='store_true', help='Use discovery mode and remember it as the default')
    parser.add_argument('--beamng-host', default=settings.HOST, help='BeamNG IP in advanced mode')
    parser.add_argument('--beamng-port', type=int, default=settings.BEAMNG_PORT, help='BeamNG port in advanced mode')
    parser.add_argument('--receiver-host', default=settings.HOST, help='Receiver bind IP in advanced mode')
    parser.add_argument('--receiver-port', type=int, default=settings.RECEIVER_PORT, help='Receiver port in advanced mode')
    parser.add_argument('--allow-lan', action='store_true', help='Bind on 0.0.0.0 instead of 127.0.0.1 in discovery mode')
    args = parser.parse_args()
    if args.advanced or args.discovery:
        settings.set_pref('python', 'advanced', args.advanced)
    advanced = bool(settings.get_pref('python', 'advanced', False))
    recorder = UsdRecorder(log)
    sync_handler = functools.partial(on_sync, recorder, args.out, args.capture_fps)

    if advanced:
        host, port, beamng_addr = args.receiver_host, args.receiver_port, (args.beamng_host, args.beamng_port)
    else:
        host, port, beamng_addr = settings.receiver_bind_host(True if args.allow_lan else None), None, None
    session = bnglink.LinkSession(
        host, port, beamng_addr,
        {'init': on_init, 'sync': sync_handler}, log,
        endpoint_name='Python - record')
    recorder.attach(session)
    log(f'listening on {host}:{session.comm.bound_port}')
    try:
        while True:
            session.poll()
            time.sleep(IDLE_INTERVAL)
    except KeyboardInterrupt:
        log('stopping')
    finally:
        if recorder.active:
            recorder.stop()
        session.close()


if __name__ == '__main__':
    main()
