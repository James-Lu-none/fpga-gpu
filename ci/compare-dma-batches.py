#!/usr/bin/env python3
"""Compare actual pre-queue and current KMD batches with identical shared harness."""
import argparse
import csv
from pathlib import Path
import statistics

from dma_batch_data import load_pair


def compare(old, new):
    rows = []
    for key, current in sorted(new['records'].items()):
        count, size, mode, interface, depth, repeat = key
        baseline = old['records'][(count, size, mode, 'sync', 1, repeat)]
        row = dict(processes=count, bytes=size, mode=mode, interface=interface, depth=depth,
                   repeat=repeat, operations_per_process=current['config']['operations_per_process'],
                   total_bytes=current['completed_bytes'])
        for label, r in [('old', baseline), ('new', current)]:
            row[label + '_submission_ms'] = r['submission_ns'] / 1e6
            row[label + '_completion_ms'] = r['wall_ns'] / 1e6
            row[label + '_remaining_drain_ms'] = r['drain_after_submit_ns'] / 1e6
            row[label + '_mib_s'] = r['aggregate_mib_s']
        row.update(submission_speedup=baseline['submission_ns'] / current['submission_ns'],
                   completion_speedup=baseline['wall_ns'] / current['wall_ns'],
                   new_eagain=current['eagain'],
                   new_min_slots=min(w['slots'] for w in current['workers']),
                   new_max_slots=max(w['slots'] for w in current['workers']))
        rows.append(row)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('old', type=Path)
    parser.add_argument('new', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    old, new = load_pair(args.old, args.new)
    rows = compare(old, new)
    if args.output.exists() and any(args.output.iterdir()):
        parser.error('Use an empty report directory to preserve previous comparisons')
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / 'comparison.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    config = new['provenance']['configuration']
    lines = ['# Historical versus current DMA batches', '',
        f'Each of N processes performs M={config["operations_per_process"]} independent operations; {config["repeats"]} repetitions.',
        'Shared benchmark source hashes, compiler, N/M/sizes/directions, kernel, PCIe link and CPU settings match.',
        f'Old KMD reference: `{old["provenance"]["kernel_reference"]}`.',
        f'New KMD reference: `{new["provenance"]["kernel_reference"]}`.', '',
        'Times use batch endpoints across all processes, not mean per-request latency.',
        'Old sync submission returns imply completion; new async SUBMIT returns imply acceptance.',
        'Submitting sooner means the caller can continue sooner; it does not mean DMA finished sooner.',
        'Tables select N=1/16/64; every process count and repetition is in comparison.csv.', '']
    for mode in config['modes']:
        lines += [f'## {mode}', '',
            '| N | Bytes/request | New interface/depth | Old submit all ms | Old complete all ms | New submit all ms | New complete all ms | Submit speedup | Complete speedup | EAGAIN |',
            '| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
        keys = sorted({(r['bytes'], r['processes'], r['interface'], r['depth']) for r in rows
                       if r['mode'] == mode and r['processes'] in (1, 16, 64)})
        for size, count, interface, depth in keys:
            runs = [r for r in rows if (r['bytes'], r['processes'], r['mode'], r['interface'], r['depth'])
                    == (size, count, mode, interface, depth)]
            median = lambda key: statistics.median(r[key] for r in runs)
            old_submit, old_end, new_submit, new_end = [median(key) for key in
                ('old_submission_ms', 'old_completion_ms', 'new_submission_ms', 'new_completion_ms')]
            lines.append(f'| {count} | {size} | {interface}/{depth} | {old_submit:.3f} | {old_end:.3f} | '
                f'{new_submit:.3f} | {new_end:.3f} | {old_submit / new_submit:.2f}x | {old_end / new_end:.2f}x | {median("new_eagain"):g} |')
        lines.append('')
    lines += ['Tables use medians of batch times; speedups are ratios of those medians. Raw CSV preserves each repetition.',
        'Depth and memory quotas can force WAIT/retry before all M operations fit; submission includes this backpressure.',
        'Small differences need further repeated/controlled experiments; no speed threshold was used.',
        'Historical KMD was not instrumented. Profile counters unavailable there were not fabricated.']
    (args.output / 'summary.md').write_text('\n'.join(lines) + '\n')
    print(f'PASS: {len(old["records"])} historical cells versus {len(new["records"])} current cells; {args.output}')


if __name__ == '__main__':
    main()
