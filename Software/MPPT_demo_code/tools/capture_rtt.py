#!/usr/bin/env python3
"""Capture OpenOCD RTT TCP output as CSV with comments. Standard library only."""
import argparse
from pathlib import Path
import socket


def main():
    parser = argparse.ArgumentParser(description='Capture Solarbank MPPT RTT logs')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=9090)
    parser.add_argument('--out', default='mppt_demo.csv')
    args = parser.parse_args()
    dest = Path(args.out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f'Connecting to {args.host}:{args.port}. Press Ctrl+C to stop.')
    try:
        with socket.create_connection((args.host, args.port), timeout=10) as sock, \
                dest.open('w', encoding='utf-8', newline='') as fout:
            sock.settimeout(None)
            pending = b''
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    decoded = line.decode('utf-8', errors='replace').strip('\r')
                    fout.write(decoded + '\n')
                    fout.flush()
                    print(decoded)
    except KeyboardInterrupt:
        print('\nRecording stopped.')
    except (OSError, ConnectionError) as exc:
        print(f'Connection error: {exc}')
        return 1
    print(f'Log saved as: {dest}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
