#!/usr/bin/env python3
"""Keep the last prepared binary and the last successfully programmed Flash image."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile


class BitstreamCache:
    def __init__(self):
        repo = os.environ.get('GITHUB_REPOSITORY', 'local/fpga-gpu')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo) or '..' in repo:
            raise ValueError('Invalid repository cache namespace')
        root = Path(os.environ.get('LOCAL_ARTIFACT_ROOT', '/home/github-runner/ci-artifacts'))
        self.root = root / repo / 'bitstream-cache'
        # Static testbench identity, without querying the board.
        target = (os.environ.get('DUT_SSH_TARGET', 'user@10.0.0.7') + '\n' +
                  os.environ.get('ARDUINO_DEVICE', '/dev/ttyACM0'))
        key = hashlib.sha256(target.encode()).hexdigest()[:16]
        self.flash = self.root / key / 'last-flash.bin'

    @staticmethod
    def digest(path):
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        return digest.hexdigest()

    def reusable(self, expected, mode):
        if mode != 'flash':
            return False
        try:
            return self.flash.is_file() and self.digest(self.flash) == expected.lower()
        except OSError:
            return False

    def invalidate(self):
        self.flash.unlink(missing_ok=True)

    def remember(self, source, expected, prepared=False):
        if not re.fullmatch(r'[0-9a-fA-F]{64}', expected):
            raise ValueError('Invalid bitstream SHA-256')
        destination = self.root / 'last-prepared.bin' if prepared else self.flash
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
                temporary = Path(stream.name)
                with source.open('rb') as binary:
                    shutil.copyfileobj(binary, stream)
            if self.digest(temporary) != expected.lower():
                raise ValueError('Bitstream changed while copying into cache')
            temporary.replace(destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        print(f'Cached bitstream: {destination}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepared', 'reusable'])
    parser.add_argument('--binary', type=Path)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--mode', choices=['flash', 'sram'], default='flash')
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    cache = BitstreamCache()
    if args.action == 'prepared':
        if args.binary is None:
            parser.error('prepared requires --binary')
        cache.remember(args.binary, args.sha256, prepared=True)
    else:
        reuse = not args.force and cache.reusable(args.sha256, args.mode)
        print(f'Flash cache: {"hit; skip programming" if reuse else "miss; program image"}')
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with open(output, 'a') as stream:
                stream.write(f'reuse={str(reuse).lower()}\n')


if __name__ == '__main__':
    main()
