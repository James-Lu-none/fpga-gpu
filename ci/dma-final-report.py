#!/usr/bin/env python3
"""Strict, matched summary of final DMA ablation; no fabricated absent samples."""
import csv
import json
from pathlib import Path
import statistics
import sys

VARIANTS = ('v0', 'v1', 'v2', 'v3d8', 'v3d64')
SIZES = {256: 128 * 1024**2, 4096: 1024**3, 1048576: 4 * 1024**3}
DIAG_ROUNDS = {1, 4}
ROUNDS = set(range(1, 7))
PAIRS = (('v0','v1'), ('v1','v2'), ('v2','v3d8'), ('v2','v3d64'), ('v3d8','v3d64'))
BARE_METRICS = ('mib_s','iops','wall_ms','p95_us','p99_us','submission_ms',
                'caller_cpu_us_per_op','system_active_us_per_op','voluntary_per_op',
                'involuntary_per_op','eagain_per_op','max_slots','max_peak')
DIAG_METRICS = ('engine_hold_us','engine_acquire_us','prepare_us','release_us',
                'queue_wait_us','completion_wait_us','start_irq_us','irq_resume_us',
                'mutex_spin_elapsed_us_per_op','mutex_sleep_elapsed_us_per_op',
                'pinned_peak_bytes','kernel_peak_bytes','run_duty_pct',
                'idle_residency_us_per_op')


def write_csv(path, rows):
    with path.open('w') as stream:
        w = csv.DictWriter(stream, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def stage(profile, name):
    items = [profile['metrics'][f'{name}_{d}'] for d in ('h2c','c2h')]
    n = sum(x['n'] for x in items)
    return sum(x['ns'] for x in items) / n / 1000 if n else None


def lock_phase(profile, field, ops):
    values = [profile['locks']['engine_' + d][field] for d in ('h2c','c2h')]
    return sum(values) / ops / 1000 if all(v is not None for v in values) else None


def idle_residency(series, ops):
    before, after = series['idle_before'], series['idle_after']
    if not before or before.keys() != after.keys():
        return None
    values = []
    for key in before:
        a, b = before[key], after[key]
        if a['time_us'] is None or b['time_us'] is None or a['name'] != b['name'] or b['time_us'] < a['time_us']:
            return None
        values.append(b['time_us'] - a['time_us'])
    return sum(values) / ops


def measure(row, meta, variant, rnd):
    c = row['config']
    ops = c['total_bytes'] // c['bytes']
    cpu = row['cpu']['cpus']['cpu']
    active = None
    if cpu['ticks'] and not cpu['decreased_fields']:
        active = cpu['ticks'] / meta['clock_ticks_per_second'] * 1e6 * sum(
            cpu['percent'][k] for k in ('user','nice','system','hardirq','softirq')) / 100 / ops
    out = dict(round=rnd, variant=variant, processes=c['processes'], bytes=c['bytes'],
               direction=c['mode'], total_bytes=c['total_bytes'], operations=ops,
               profiled=c['profiled'], mib_s=row['aggregate_mib_s'],
               iops=row['aggregate_mib_s'] * 1048576 / c['bytes'],
               wall_ms=row['wall_ns'] / 1e6, p95_us=row['latency_p95_ns'] / 1000,
               p99_us=row['latency_p99_ns'] / 1000, submission_ms=row['submission_ns'] / 1e6,
               caller_cpu_us_per_op=(row['user_us'] + row['system_us']) / ops,
               system_active_us_per_op=active, voluntary_per_op=row['voluntary'] / ops,
               involuntary_per_op=row['involuntary'] / ops, eagain_per_op=row['eagain'] / ops,
               max_slots=max(w['slots'] for w in row['workers']),
               max_peak=max(w['peak'] for w in row['workers']))
    out.update({m:None for m in DIAG_METRICS})
    if c['profiled']:
        p = row['kernel']
        for metric, key in (('engine_hold_us','engine_hold'), ('engine_acquire_us','engine_acquire'),
                            ('prepare_us','prepare'), ('release_us','release'),
                            ('queue_wait_us','queue'), ('completion_wait_us','completion_wait'),
                            ('start_irq_us','start_irq'), ('irq_resume_us','irq_resume')):
            out[metric] = stage(p, key)
        out['mutex_spin_elapsed_us_per_op'] = lock_phase(p,'spin',ops)
        out['mutex_sleep_elapsed_us_per_op'] = lock_phase(p,'sleep',ops)
        out['pinned_peak_bytes'] = p['memory']['resources']['pinned_page_ref_bytes']['peak']
        out['kernel_peak_bytes'] = p['memory']['resources']['kernel_accounted_bytes']['peak']
        directions = ('h2c','c2h') if c['mode'] == 'duplex' else (c['mode'],)
        duties = [p['engines'][d]['run_active_ratio'] for d in directions]
        out['run_duty_pct'] = 100 * statistics.mean(duties) if all(x is not None for x in duties) else None
        out['idle_residency_us_per_op'] = idle_residency(row['diagnostic_series'], ops)
    return out


def stats(values):
    # Raw rounds stay available; IQR uses inclusive sample quartiles.
    vals = [v for v in values if v is not None]
    if not vals:
        return dict(n=0,median=None,min=None,max=None,q1=None,q3=None)
    q = statistics.quantiles(vals,n=4,method='inclusive') if len(vals)>1 else [vals[0]]*3
    return dict(n=len(vals),median=statistics.median(vals),min=min(vals),max=max(vals),q1=q[0],q3=q[2])


def main(root):
    raw, grouped = [], {}
    settings = None
    for rnd in sorted(ROUNDS):
        for variant in VARIANTS:
            prefix = f'dma-final-r{rnd}-{variant}'
            for scope, modes, counts in (('h2c',('h2c',),(1,4,16)),('validation',('c2h','duplex'),(16,))):
                for size, total in SIZES.items():
                    directory = root / f'{prefix}-{scope}-{size}'
                    meta = json.loads((directory/'metadata.json').read_text())
                    env = {k:meta[k] for k in ('kernel','architecture','logical_cpus','affinity',
                        'clock_ticks_per_second','cpu0_governor','cpu_policy_settings','kernel_accounting_config')}
                    if settings is None:
                        settings = env
                    if env != settings:
                        raise ValueError(f'CPU/kernel policy changed: {directory}')
                    assert meta['dma_channel_limit'] == '2'
                    assert meta['dma_coarse_locking'] == ('Y' if variant in ('v0','v1') else 'N')
                    assert meta['dma_polling'] == ('Y' if variant == 'v0' else 'N')
                    expected = {(n,d,profiled) for n in counts for d in modes
                                for profiled in ([False,True] if rnd in DIAG_ROUNDS else [False])}
                    for line in (directory/'results.jsonl').read_text().splitlines():
                        row = json.loads(line)
                        c = row['config']
                        expected.remove((c['processes'],c['mode'],c['profiled']))
                        assert c['bytes'] == size and c['total_bytes'] == total and c['warmup'] == 16
                        assert c['polling'] == (variant == 'v0')
                        assert (c['interface'], c['depth']) == (
                            ('async',int(variant[3:])) if variant.startswith('v3d') else ('sync',1))
                        assert bool(row.get('diagnostic_series')) == c['profiled']
                        record = measure(row,meta,variant,rnd)
                        raw.append(record)
                        key = (c['processes'],size,c['mode'],variant,c['profiled'])
                        runs = grouped.setdefault(key,{})
                        assert rnd not in runs
                        runs[rnd] = record
                    assert not expected, (directory, expected)
    assert len(raw) == 600, len(raw)
    write_csv(root/'dma-final-runs.csv',raw)
    summary = []
    for (n,size,mode,variant,profiled), runs in sorted(grouped.items()):
        assert set(runs) == (DIAG_ROUNDS if profiled else ROUNDS)
        metrics = DIAG_METRICS if profiled else BARE_METRICS
        for metric in metrics:
            summary.append(dict(processes=n,bytes=size,direction=mode,variant=variant,
                profiled=profiled,metric=metric,**stats([r[metric] for r in runs.values()])))
    write_csv(root/'dma-final-summary.csv',summary)
    paired = []
    for n,size,mode in sorted({key[:3] for key in grouped}):
        for old,new in PAIRS:
            for profiled in (False,True):
                a,b = (grouped[(n,size,mode,v,profiled)] for v in (old,new))
                for metric in (DIAG_METRICS if profiled else BARE_METRICS):
                    av,bv = [a[r][metric] for r in sorted(a)], [b[r][metric] for r in sorted(b)]
                    differences = [y-x if x is not None and y is not None else None for x,y in zip(av,bv)]
                    ratios = [y/x if x is not None and y is not None and x != 0 else None for x,y in zip(av,bv)]
                    st = stats(ratios)
                    diff = stats(differences)
                    paired.append(dict(processes=n,bytes=size,direction=mode,profiled=profiled,
                        old=old,new=new,metric=metric,ratio_new_over_old_median=st['median'],
                        ratio_min=st['min'],ratio_max=st['max'],ratio_q1=st['q1'],ratio_q3=st['q3'],
                        ratio_n=st['n'],delta_median=diff['median'],delta_min=diff['min'],delta_max=diff['max'],
                        n_new_gt_old=sum(x is not None and x>0 for x in differences),
                        n_new_lt_old=sum(x is not None and x<0 for x in differences),
                        n_equal=sum(x is not None and x==0 for x in differences)))
    write_csv(root/'dma-final-paired.csv',paired)
    lines = ['# Final matched DMA architecture evaluation','',
        'Fixed Gen2 x2 link, 2 H2C + 2 C2H, identical KMD and private requests.',
        'V0 polling/coarse; V1 IRQ/coarse; V2 IRQ/reduced; V3 IRQ/reduced async depth 8 or 64.',
        'Six matched bare rounds; two separate diagnostic rounds (1, 4). Full H2C scaling; C2H/duplex at N=16.',
        '128 MiB for 256 B, 1 GiB for 4 KiB, 4 GiB for 1 MiB. Six-run median [min, max]; raw values and IQR in CSV.',
        'CPU rusage excludes async workers. Whole-system active core-time includes unrelated work and tick accounting. Neither is energy.',
        'Async latency includes queueing/admission/reaping; async submission means acceptance, not hardware completion.',
        'Profiled stage durations and memory peaks are separate from bare performance. IRQ-only stages are unavailable in polling.',
        '', '## 16-process H2C — bare runs', '',
        '| Payload | Variant | MiB/s | Caller CPU us/op | System active us/op | P95 us |',
        '|---:|---|---:|---:|---:|---:|']
    def fmt(values):
        st=stats(values)
        return f"{st['median']:.2f} [{st['min']:.2f}, {st['max']:.2f}]" if st['n'] else 'N/A'
    for size in SIZES:
        for variant in VARIANTS:
            runs=grouped[(16,size,'h2c',variant,False)].values()
            values=[fmt([r[k] for r in runs]) for k in ('mib_s','caller_cpu_us_per_op','system_active_us_per_op','p95_us')]
            lines.append('| '+ ' | '.join([str(size),variant,*values])+' |')
    lines += ['', 'Per-round data: dma-final-runs.csv. Paired changes: dma-final-paired.csv.',
        'Optional CPUIdle counters and timestamped frequency/temperature/CPU/DMA completion samples: per-cell results.jsonl.',
        'No performance threshold; all payload and completion validations must pass.']
    (root/'dma-final-summary.md').write_text('\n'.join(lines)+'\n')


if __name__ == '__main__':
    main(Path(sys.argv[1]))
