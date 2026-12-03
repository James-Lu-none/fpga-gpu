#!/usr/bin/env python3
"""Verify KMD provenance, then run a bounded N-process/M-operation comparison."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys


def main():
    driver, logs, configuration = map(Path, sys.argv[1:])
    config = json.loads(configuration.read_text())
    reference_path = driver / 'tests/dma-kernel-reference.json'
    reference = json.loads(reference_path.read_text())
    for name, expected in reference['files'].items():
        path = Path(name)
        if path.is_absolute() or '..' in path.parts:
            raise ValueError('Invalid kernel provenance path')
        actual = hashlib.sha256((driver / path).read_bytes()).hexdigest()
        if actual != expected:
            raise ValueError(f'Historical/current KMD reference changed: {name}')
    (logs / 'dma-kernel-reference.json').write_text(json.dumps(reference, indent=2) + '\n')
    sources = ['benchmark_dma_process.c', 'run_dma_matrix.py', 'dma_matrix_case.py',
               'dma_matrix_report.py', 'dma_submission_report.py', 'dma_profile.py']
    sources += sorted(path.name for path in (driver / 'tests').glob('dma_process_*') if path.suffix in ('.c', '.h'))
    provenance = dict(configuration=config, kernel_reference=reference['commit'],
        compiler=subprocess.check_output(['cc', '--version'], text=True).splitlines()[0],
        benchmark_sources={name: hashlib.sha256((driver / 'tests' / name).read_bytes()).hexdigest()
                           for name in sources})
    (logs / 'dma-batch-provenance.json').write_text(json.dumps(provenance, indent=2) + '\n')
    environment_path = logs / 'dma-benchmark-environment.json'
    environment = json.loads(environment_path.read_text())
    environment['batch_configuration'] = config
    for key in ('iterations_per_worker', 'warmup_per_worker', 'benchmark_modes', 'latency_scope'):
        environment.pop(key, None)
    environment_path.write_text(json.dumps(environment, indent=2) + '\n')
    command = [sys.executable, '-u', str(driver / 'tests/run_dma_matrix.py'), '--bare-only',
        '--processes', ','.join(map(str, config['processes'])),
        '--sizes', ','.join(map(str, config['sizes'])),
        '--depths', ','.join(map(str, config['depths'])),
        '--operations-per-process', str(config['operations_per_process']),
        '--repeats', str(config['repeats']), '--seed', str(config['seed']),
        '--output', str(logs / 'dma-matrix'), '--modes', *config['modes']]
    if config['legacy_sync']:
        command += ['--legacy-sync']
    print(f'Verified unmodified KMD reference: {reference["commit"]}', flush=True)
    subprocess.run(command, check=True)


if __name__ == '__main__':
    main()
