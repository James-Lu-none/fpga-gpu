"""PCIe readiness must recognize both images and reject a downgraded new link."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest

from dut import verify_endpoint


class EndpointTests(unittest.TestCase):
    def test_new_identity_and_negotiated_link(self):
        with tempfile.TemporaryDirectory() as name, redirect_stdout(io.StringIO()):
            endpoint = Path(name)
            (endpoint / 'resource').write_text('100000 13ffff 200\n200000 20ffff 200\n')
            (endpoint / 'device').write_text('0x7022\n')
            (endpoint / 'config').write_bytes(bytes.fromhex('ee102270'))
            (endpoint / 'current_link_speed').write_text('5.0 GT/s PCIe\n')
            (endpoint / 'current_link_width').write_text('2\n')
            self.assertTrue(verify_endpoint(endpoint))
            (endpoint / 'current_link_width').write_text('1\n')
            self.assertFalse(verify_endpoint(endpoint))
            (endpoint / 'device').write_text('0x7021\n')
            (endpoint / 'config').write_bytes(bytes.fromhex('ee102170'))
            self.assertTrue(verify_endpoint(endpoint))
            (endpoint / 'config').write_bytes(b'\xff' * 4)
            self.assertFalse(verify_endpoint(endpoint))
