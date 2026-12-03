"""Reject incomparable or incomplete historical DMA benchmark data."""
import itertools
import json
import math


def read_json(path):
    return json.loads(path.read_text())


def load_run(directory):
    provenance = read_json(directory / 'dma-batch-provenance.json')
    environment = read_json(directory / 'dma-benchmark-environment.json')
    metadata = read_json(directory / 'dma-matrix/metadata.json')
    config = provenance['configuration']
    records = {}
    for line in (directory / 'dma-matrix/results.jsonl').read_text().splitlines():
        result = json.loads(line)
        c = result['config']
        key = tuple(c[k] for k in ('processes', 'bytes', 'mode', 'interface', 'depth', 'repeat'))
        if key in records or c['profiled'] or c['legacy_sync'] != config['legacy_sync']:
            raise ValueError('Duplicate/profiled/wrong-driver comparison cell')
        expected_bytes = c['processes'] * c['bytes'] * config['operations_per_process']
        if c['total_bytes'] != expected_bytes or result['completed_bytes'] != expected_bytes:
            raise ValueError('Fixed N*M*bytes work changed')
        if (not 0 < result['submission_ns'] <= result['wall_ns'] or
                result['submission_ns'] + result['drain_after_submit_ns'] != result['wall_ns']):
            raise ValueError('Invalid batch timestamp endpoints')
        expected_speed = expected_bytes / 1048576 / (result['wall_ns'] / 1e9)
        if not math.isfinite(result['aggregate_mib_s']) or not math.isclose(
                result['aggregate_mib_s'], expected_speed, rel_tol=1e-5, abs_tol=1e-6):
            raise ValueError('Aggregate throughput is inconsistent with batch completion')
        records[key] = result
    variants = [('sync', 1)] + ([] if config['legacy_sync'] else [('async', d) for d in config['depths']])
    expected_keys = {(n, size, mode, interface, depth, repeat)
        for n, size, mode, (interface, depth), repeat in itertools.product(
            config['processes'], config['sizes'], config['modes'], variants, range(config['repeats']))}
    if (set(records) != expected_keys or metadata['planned_cells'] != len(records) or
            metadata['completed_cells'] != len(records)):
        raise ValueError('Incomplete or unexpected comparison matrix')
    reference = read_json(directory / 'dma-kernel-reference.json')
    if reference['commit'] != provenance['kernel_reference']:
        raise ValueError('KMD source provenance differs')
    return dict(provenance=provenance, environment=environment, metadata=metadata, records=records)


def load_pair(old_directory, new_directory):
    old, new = load_run(old_directory), load_run(new_directory)
    a, b = old['provenance'], new['provenance']
    if not a['configuration']['legacy_sync'] or b['configuration']['legacy_sync']:
        raise ValueError('Expected historical sync-only and new-driver runs')
    if {k: v for k, v in a['configuration'].items() if k != 'legacy_sync'} != {
            k: v for k, v in b['configuration'].items() if k != 'legacy_sync'}:
        raise ValueError('Old/new workload configuration changed')
    if a['benchmark_sources'] != b['benchmark_sources'] or a['compiler'] != b['compiler']:
        raise ValueError('Benchmark sources/compiler changed')
    for key in ('kernel', 'architecture', 'logical_cpus', 'cpu0_governor',
                'pci_device', 'pci_link_speed', 'pci_link_width'):
        if old['environment'][key] != new['environment'][key]:
            raise ValueError(f'Old/new environment changed: {key}')
    if old['metadata']['affinity'] != new['metadata']['affinity']:
        raise ValueError('Old/new CPU affinity changed')
    return old, new
