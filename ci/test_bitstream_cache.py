import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bitstream_cache import BitstreamCache


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.environment = patch.dict(os.environ, {
            'LOCAL_ARTIFACT_ROOT': self.directory.name,
            'GITHUB_REPOSITORY': 'test/repository',
            'DUT_SSH_TARGET': 'board-one',
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.source = Path(self.directory.name) / 'top.bin'
        self.source.write_bytes(b'known flash image')
        self.sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.cache = BitstreamCache()

    def test_only_successfully_recorded_flash_can_be_reused(self):
        self.assertFalse(self.cache.reusable(self.sha, 'flash'))
        self.cache.remember(self.source, self.sha, prepared=True)
        self.assertFalse(self.cache.reusable(self.sha, 'flash'))
        self.cache.remember(self.source, self.sha)
        self.assertTrue(self.cache.reusable(self.sha, 'flash'))
        self.assertFalse(self.cache.reusable(self.sha, 'sram'))
        self.cache.invalidate()
        self.assertFalse(self.cache.reusable(self.sha, 'flash'))

    def test_changed_or_corrupt_binary_misses(self):
        self.cache.remember(self.source, self.sha)
        self.assertFalse(self.cache.reusable('0' * 64, 'flash'))
        self.cache.flash.write_bytes(b'corrupt')
        self.assertFalse(self.cache.reusable(self.sha, 'flash'))

    def test_wrong_hash_is_never_published(self):
        with self.assertRaises(ValueError):
            self.cache.remember(self.source, '0' * 64)
        self.assertFalse(self.cache.flash.exists())
        self.assertEqual(list(self.cache.flash.parent.iterdir()), [])

    def test_other_testbench_has_its_own_cache(self):
        self.cache.remember(self.source, self.sha)
        with patch.dict(os.environ, {'DUT_SSH_TARGET': 'board-two'}):
            self.assertFalse(BitstreamCache().reusable(self.sha, 'flash'))


if __name__ == '__main__':
    unittest.main()
