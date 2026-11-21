#!/usr/bin/env python3
"""Summarize baseline sweep and P&O runs from captured CSV. Standard library only."""
import argparse
import csv
from pathlib import Path
import statistics as stats


def load_rows(path: Path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        lines = (line for line in stream if line.strip() and not line.startswith('#'))
        for record in csv.DictReader(lines):
            if record.get('phase') not in ('SCAN', 'RUN', 'WAIT'):
                continue
            try:
                yield {
                    't': int(record['time_ms']),
                    'phase': record['phase'],
                    'run': int(record['run']),
                    'step': int(record['step_pos']),
                    'code': int(record['code']),
                    'power': int(record['power_mw']),
                    'voltage': int(record['panel_mv']),
                    'battery': int(record['battery_mv']),
                    'lost': int(record['lost_rows']),
                }
            except (ValueError, TypeError, KeyError):
                continue


def main():
    parser = argparse.ArgumentParser(description='Analyze Solarbank MPPT demo log')
    parser.add_argument('csv_file', type=Path)
    parser.add_argument('--plot', action='store_true', help='Save power-over-time plot (requires matplotlib)')
    args = parser.parse_args()
    rows = list(load_rows(args.csv_file))
    if not rows:
        print('No valid rows. Check RTT connection and CSV header.')
        return 1
    scan = [r for r in rows if r['phase'] == 'SCAN']
    if scan:
        maximum = max(scan, key=lambda r: r['power'])
        print(f"SCAN: {len(scan)} points, max observed {maximum['power']} mW at code {maximum['code']}")
    else:
        print('SCAN: no data')
    print('\nP&O comparison (last 15 samples of each run):')
    print('Run  Step  Samples   Mean[mW]   Std[mW]   Max[mW]   Code range')
    for run in (1, 2, 3, 4):
        samples = [r for r in rows if r['phase'] == 'RUN' and r['run'] == run]
        if not samples:
            continue
        tail = samples[-15:]
        values = [r['power'] for r in tail]
        mean = stats.fmean(values)
        stdev = stats.pstdev(values)
        print(f"{run:3d}  {samples[0]['step']:4d}  {len(samples):7d}  "
              f"{mean:9.1f}  {stdev:8.1f}  {max(r['power'] for r in samples):8d}  "
              f"{min(r['code'] for r in samples):3d}-{max(r['code'] for r in samples):3d}")
    lost = max(r['lost'] for r in rows)
    if lost:
        print(f'\nWARNING: at least {lost} log rows dropped; repeat with RTT connected early.')
    if args.plot:
        try:
            import matplotlib.pyplot as plt
        except ImportError:
            print('Install matplotlib to use --plot: python -m pip install matplotlib')
            return 1
        for run in (0, 1, 2, 3, 4):
            samples = [r for r in rows if
                       (r['phase'] == 'SCAN' if run == 0 else
                        r['phase'] == 'RUN' and r['run'] == run)]
            if samples:
                time_s = [(r['t'] - samples[0]['t']) / 1000 for r in samples]
                label = 'SCAN' if run == 0 else f"RUN {run} / step {samples[0]['step']}"
                plt.plot(time_s, [r['power'] for r in samples], label=label)
        plt.xlabel('Seconds within phase')
        plt.ylabel('Panel power [mW]')
        plt.legend()
        plt.grid(True)
        out = args.csv_file.with_suffix('.png')
        plt.savefig(out, dpi=160, bbox_inches='tight')
        print(f'Plot saved: {out}')
    print('\nInterpret carefully: light, battery voltage and charge-control behaviour may drift.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
