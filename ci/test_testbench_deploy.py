"""Verify that selecting batch mode also deploys its executable configuration."""
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import testbench


class DeploymentTests(unittest.TestCase):
    def test_batch_configuration_and_runner_are_packaged_together(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts, logs = root / 'ci', root / 'logs'
            scripts.mkdir()
            logs.mkdir()
            names = ['dut.py', 'hardware-test.sh', 'dma-batch.py', 'dma-batch.json']
            for name in names:
                (scripts / name).write_text(name)
            with patch.object(testbench, 'HERE', scripts), \
                 patch.object(testbench, 'ssh_command', return_value=['ssh', 'fixture']), \
                 patch.object(testbench.subprocess, 'check_output', return_value='/tmp/fpgagpu-ci.0123456789\n'), \
                 patch.object(testbench.subprocess, 'run'):
                testbench.deploy(logs)
            with tarfile.open(logs / 'deployment.tar.gz') as archive:
                self.assertEqual(set(archive.getnames()), {'ci/' + name for name in names})
