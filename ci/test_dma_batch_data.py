import copy
import csv
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from dma_batch_data import load_pair


def fixture(directory, legacy):
    matrix = directory / 'dma-matrix'
    matrix.mkdir(parents=True)
    config = dict(legacy_sync=legacy, processes=[1], sizes=[4096], depths=[1], modes=['h2c'],
                  operations_per_process=2, repeats=1, seed=0)
    reference = 'a' * 40 if legacy else 'b' * 40
    provenance = dict(configuration=config, compiler='cc fixture', kernel_reference=reference,
                      benchmark_sources={'benchmark.c': '0' * 64})
    environment = dict(kernel='fixture', architecture='x86_64', logical_cpus=1,
                       cpu0_governor='performance', pci_device='fixture',
                       pci_link_speed='5 GT/s', pci_link_width='1')
    records = []
    for interface in (['sync'] if legacy else ['sync', 'async']):
        submitted = 100 if interface == 'async' else 1000
        c = dict(processes=1, bytes=4096, mode='h2c', interface=interface, depth=1, repeat=0,
                 total_bytes=8192, operations_per_process=2, profiled=False, legacy_sync=legacy)
        records.append(dict(config=c, completed_bytes=8192, submission_ns=submitted, wall_ns=1000,
            drain_after_submit_ns=1000 - submitted, aggregate_mib_s=7812.5, eagain=0,
            workers=[dict(slots=1)]))
    for name, value in [('dma-batch-provenance.json', provenance),
                        ('dma-benchmark-environment.json', environment),
                        ('dma-kernel-reference.json', {'commit': reference, 'files': {}})]:
        (directory / name).write_text(json.dumps(value))
    (matrix / 'metadata.json').write_text(json.dumps(dict(
        planned_cells=len(records), completed_cells=len(records), affinity=[0])))
    (matrix / 'results.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in records))


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.old, self.new = self.root / 'old', self.root / 'new'
        fixture(self.old, True)
        fixture(self.new, False)

    def tearDown(self):
        self.temporary.cleanup()

    def test_submission_speedup_is_not_completion_speedup(self):
        output = self.root / 'comparison'
        subprocess.run(['python3', str(Path(__file__).with_name('compare-dma-batches.py')),
                        str(self.old), str(self.new), '--output', str(output)], check=True,
                       capture_output=True)
        with (output / 'comparison.csv').open() as stream:
            rows = list(csv.DictReader(stream))
        asynchronous = next(r for r in rows if r['interface'] == 'async')
        self.assertEqual(float(asynchronous['submission_speedup']), 10)
        self.assertEqual(float(asynchronous['completion_speedup']), 1)

    def test_reject_changed_harness_or_work(self):
        path = self.new / 'dma-batch-provenance.json'
        original = json.loads(path.read_text())
        for change in ('benchmark_sources', 'configuration'):
            value = copy.deepcopy(original)
            if change == 'benchmark_sources':
                value[change]['benchmark.c'] = '1' * 64
            else:
                value[change]['operations_per_process'] = 3
            path.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                load_pair(self.old, self.new)

    def test_reject_partial_matrix(self):
        path = self.new / 'dma-matrix/results.jsonl'
        path.write_text(path.read_text().splitlines()[0] + '\n')
        with self.assertRaises(ValueError):
            load_pair(self.old, self.new)
