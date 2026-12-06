#!/usr/bin/env python3
"""Testbench CLI: Arduino/SSH connectivity, bundle validation and Vivado Lab loading."""
import argparse
import array
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import subprocess
import tarfile
import termios
import time
from bitstream_cache import BitstreamCache

HERE = Path(__file__).resolve().parent


def log(message):
    print(f'[{time.strftime("%Y-%m-%dT%H:%M:%S%z")}] {message}', flush=True)


class Arduino:
    def __init__(self, device):
        self.fd = os.open(device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        self.pending = b''
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            attrs = termios.tcgetattr(self.fd)
            attrs[0] = attrs[1] = attrs[3] = 0
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[4] = attrs[5] = termios.B9600
            attrs[6][termios.VMIN] = attrs[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
            # Match the known-working on_off_test.py DTR sequence, including
            # QEMU USB/serial forwarding. Disable hardware flow control above.
            dtr = array.array('i', [termios.TIOCM_DTR])
            fcntl.ioctl(self.fd, termios.TIOCMBIC, dtr)
            time.sleep(1)
            fcntl.ioctl(self.fd, termios.TIOCMBIS, dtr)
            time.sleep(5)
            termios.tcflush(self.fd, termios.TCIFLUSH)
            log(f'Arduino ready: {device}, 9600 baud')
        except BaseException:
            self.close()
            raise

    def close(self):
        os.close(self.fd)

    def request(self, command, expected, timeout=30):
        log(f'TX: {command}; expecting {sorted(expected)}')
        os.write(self.fd, command.encode('ascii'))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if b'\n' not in self.pending:
                remaining = max(0, deadline - time.monotonic())
                if not select.select([self.fd], [], [], remaining)[0]:
                    break
                chunk = os.read(self.fd, 4096)
                if not chunk:
                    raise RuntimeError('Arduino serial connection closed')
                self.pending += chunk
                continue
            line, self.pending = self.pending.split(b'\n', 1)
            line = line.rstrip(b'\r').decode('ascii', errors='replace')
            if not line:
                continue
            log(f'RX: {line}')
            if line in expected:
                return line
            if line.startswith('TRY:'):
                continue
            raise RuntimeError(f'Unexpected Arduino response: {line}')
        raise TimeoutError(f'Timed out waiting for response to {command}')


def set_power(controller, action):
    state = controller.request('S', {'STATUS:ON', 'STATUS:OFF'})
    if action == 'on' and state == 'STATUS:OFF':
        controller.request('O', {'REPORT:SUCCESS_ON', 'REPORT:ALREADY_ON'})
    elif action == 'off' and state == 'STATUS:ON':
        controller.request('K', {'REPORT:SUCCESS_OFF', 'REPORT:ALREADY_OFF'})
    wanted = 'STATUS:OFF' if action == 'off' else 'STATUS:ON'
    controller.request('S', {wanted})


def ssh_command():
    key = Path(os.environ.get('DUT_SSH_KEY', '/home/github-runner/.ssh/pve-core')).expanduser()
    if not key.is_file():
        raise RuntimeError(f'SSH key not found: {key}')
    return [
        'ssh', '-i', str(key), '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
        '-o', 'ConnectTimeout=10', '-o', 'StrictHostKeyChecking=no',
        '-o', 'UserKnownHostsFile=/dev/null',
        os.environ.get('DUT_SSH_TARGET', 'user@10.0.0.7'),
    ]


def wait_ssh(command, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            result = subprocess.run(command + ['hostname; uname -r; id'], capture_output=True, text=True,
                                    timeout=min(15, remaining))
            if result.returncode == 0:
                log(result.stdout.strip())
                log('PASS: Arduino power feedback and DUT SSH connection')
                return
            log(f'SSH not ready: {result.stderr.strip()}')
        except subprocess.TimeoutExpired:
            log('SSH attempt timed out')
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    raise TimeoutError('DUT SSH did not become ready within the boot deadline')


def smoke_main(args):
    # Validate SSH configuration before changing power.
    command = ssh_command() if args.power_action != 'off' else None
    controller = Arduino(os.environ.get('ARDUINO_DEVICE', '/dev/ttyACM0'))
    try:
        set_power(controller, args.power_action)
        if args.power_action == 'off':
            log('PASS: DUT power is OFF')
        else:
            wait_ssh(command)
    finally:
        controller.close()
    # No automatic power-off or recovery after failure; preserve DUT for debug.


def verify(directory, expected_sha):
    if not re.fullmatch(r'[0-9a-fA-F]{40}', expected_sha):
        raise ValueError('Expected source SHA must be a full Git commit SHA')
    source = (directory / 'source-sha.txt').read_text().strip()
    if source.lower() != expected_sha.lower():
        raise ValueError(f'Source SHA mismatch: {source}')
    entries = {}
    for line in (directory / 'bitstream.sha256').read_text().splitlines():
        match = re.fullmatch(r'([0-9a-fA-F]{64}) [ *](top\.(?:bit|bin))', line)
        if not match or match[2] in entries:
            raise ValueError('Invalid or duplicate bitstream checksum entry')
        entries[match[2]] = match[1].lower()
    if set(entries) != {'top.bit', 'top.bin'}:
        raise ValueError('Bundle must contain checksums for top.bit and top.bin')
    for name, expected in entries.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f'Missing, empty or symlinked output: {name}')
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError(f'Checksum mismatch: {name}')
    print(f'PASS: bitstream checksums and source commit {source}')


def shutdown_main():
    controller = Arduino(os.environ.get('ARDUINO_DEVICE', '/dev/ttyACM0'))
    try:
        if controller.request('S', {'STATUS:ON', 'STATUS:OFF'}) == 'STATUS:OFF':
            log('PASS: DUT power is already OFF')
            return
        try:
            command = ssh_command() + ['sudo -n shutdown -h now']
            # SSH can disconnect as the OS shuts down; power feedback is decisive.
            result = subprocess.run(command, timeout=15, check=False)
            log(f'Shutdown request SSH exit code: {result.returncode}')
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            log(f'Graceful shutdown request failed: {exc}')
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if controller.request('S', {'STATUS:ON', 'STATUS:OFF'}) == 'STATUS:OFF':
                log('PASS: DUT power is OFF after OS shutdown')
                return
            time.sleep(2)
        log('OS shutdown deadline expired; forcing power OFF via Arduino K')
        set_power(controller, 'off')
        log('PASS: DUT power is OFF after forced shutdown')
    finally:
        controller.close()


def verify_binary(directory, expected_sha, expected_digest):
    """Validate bin-only transfer against same-run producer job outputs."""
    if not re.fullmatch(r'[0-9a-fA-F]{40}', expected_sha):
        raise ValueError('Expected source SHA must be a full Git commit SHA')
    if not re.fullmatch(r'[0-9a-fA-F]{64}', expected_digest):
        raise ValueError('Missing or invalid producer binary checksum')
    path = directory / 'top.bin'
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise ValueError('Missing, empty or symlinked top.bin')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    if digest.hexdigest() != expected_digest.lower():
        raise ValueError('Checksum mismatch: top.bin')
    print(f'PASS: top.bin matches producer checksum for CI source {expected_sha}')


def run_logged(command, timeout):
    log(f'RUN: {command[0]}')
    # Stream output to workflow/tee even if the external process times out.
    subprocess.run(command, check=True, timeout=timeout)


def find_vivado_lab():
    explicit = os.environ.get('VIVADO_LAB')
    candidates = [explicit] if explicit else [
        shutil.which('vivado_lab'),
        '/opt/Xilinx/2026.1/Vivado_Lab/bin/vivado_lab',
        '/opt/Xilinx/Vivado_Lab/2026.1/bin/vivado_lab',
    ]
    for path in candidates:
        if path and Path(path).is_file() and os.access(path, os.X_OK):
            return str(Path(path).resolve())
    raise RuntimeError('Vivado Lab not found; set VIVADO_LAB to the vivado_lab executable')


def program_command(lab, action, bundle, logs, mode):
    return [lab, '-mode', 'batch', '-notrace', '-source', str(HERE.parent / 'fpga-gpu-hardware' / 'scripts' / 'program_fpga.tcl'),
            '-log', str(logs / f'lab-{action}.log'),
            '-journal', str(logs / f'lab-{action}.jou'),
            '-tclargs', action, str(bundle / 'top.bin'), mode]


def deploy(logs, components=()):
    """Deploy scripts and selected pinned source trees to an isolated directory on B."""
    archive = logs / 'deployment.tar.gz'
    with tarfile.open(archive, 'w:gz') as bundle:
        scripts = ['dut.py', 'hardware-test.sh']
        if (HERE / 'dma-final-report.py').exists():
            scripts.append('dma-final-report.py')
        if (HERE / 'dma-batch.json').exists():
            scripts += ['dma-batch.py', 'dma-batch.json']
        for name in scripts:
            bundle.add(HERE / name, arcname='ci/' + name)
        for component in components:
            source = HERE.parent / component
            tracked = subprocess.check_output(['git', '-C', str(source), 'ls-files', '-z'])
            commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True)
            (logs / f'{component}-sha.txt').write_text(commit)
            for name in tracked.decode().split('\0'):
                if name:
                    bundle.add(source / name, arcname=f'{component}/{name}', recursive=False)
    ssh = ssh_command()
    remote = subprocess.check_output(ssh + ['mktemp -d /tmp/fpgagpu-ci.XXXXXXXXXX'], text=True, timeout=20).strip()
    if not re.fullmatch(r'/tmp/fpgagpu-ci\.[A-Za-z0-9]+', remote):
        raise RuntimeError(f'Unexpected remote workspace: {remote!r}')
    (logs / 'dut-workspace.txt').write_text(remote + '\n')
    with archive.open('rb') as source:
        subprocess.run(ssh + [shlex.join(['tar', '-xzf', '-', '-C', remote])],
                       stdin=source, check=True, timeout=120)
    log(f'Deployed DUT workspace: {remote}')
    return remote


def dut_command(remote, *args):
    return ssh_command() + [shlex.join(['sudo', '-n', 'python3', '-u', f'{remote}/ci/dut.py', *args])]


@contextmanager
def capture_uart(remote, logs):
    with (logs / 'uart.log').open('wb') as output:
        process = subprocess.Popen(dut_command(remote, 'uart'), stdin=subprocess.PIPE,
                                   stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 20
            while b'UART capture ready:' not in (logs / 'uart.log').read_bytes():
                if process.poll() is not None or time.monotonic() >= deadline:
                    details = (logs / 'uart.log').read_text(errors='replace')[-4096:]
                    raise RuntimeError(f'DUT UART capture failed to start:\n{details}')
                time.sleep(0.1)
            log('Capturing DUT B /dev/ttyUSB0 at 115200 baud to uart.log')
            yield
            if process.poll() is not None:
                raise RuntimeError('DUT UART capture stopped unexpectedly; inspect uart.log')
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def load_main(args):
    bundle = args.bundle.resolve()
    verify_binary(bundle, args.source_sha, args.bin_sha256)
    lab = find_vivado_lab()
    cache = BitstreamCache()
    # A failed erase/write must never leave the previous success eligible for reuse.
    cache.invalidate()
    logs = Path('artifacts/testbench').resolve()
    logs.mkdir(parents=True, exist_ok=True)
    # Power-on is a separate job. Check state without turning the DUT on here.
    controller = Arduino(os.environ.get('ARDUINO_DEVICE', '/dev/ttyACM0'))
    try:
        set_power(controller, 'check')
        wait_ssh(ssh_command())
        run_logged(program_command(lab, 'detect', bundle, logs, args.program_mode), 90)
        remote = deploy(logs)
        with capture_uart(remote, logs):
            run_logged(dut_command(remote, 'prepare'), 30)
            run_logged(program_command(lab, 'program', bundle, logs, args.program_mode),
                       600 if args.program_mode == 'flash' else 180)
        if args.program_mode == 'flash':
            cache.remember(bundle / 'top.bin', args.bin_sha256)
        log(f'PASS: {args.program_mode.upper()} programming; PCIe validation runs in the pcie-ready job')
    finally:
        controller.close()


def pcie_ready_main(args):
    bundle = args.bundle.resolve()
    verify_binary(bundle, args.source_sha, args.bin_sha256)
    logs = Path('artifacts/pcie-ready').resolve()
    logs.mkdir(parents=True, exist_ok=True)
    result = {'program_mode': args.program_mode, 'direct': 'failed',
              'recovery': 'not-needed', 'result': 'failed'}
    try:
        # SSH transport failures may mean B hung during FPGA reconfiguration.
        try:
            remote = deploy(logs)
            run_logged(dut_command(remote, 'rescan'), 75)
            result['direct'] = 'passed'
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, subprocess.CalledProcessError) and exc.returncode not in (75, 255):
                raise  # Ambiguous devices/bound drivers are not recovery candidates.
            log(f'WARNING: Direct PCIe recovery failed: {exc}')
            result['recovery'] = ('power-cycle-and-sram-reload' if args.program_mode == 'sram'
                                  else 'power-cycle')
            log(f'FALLBACK: {result["recovery"]}; one attempt only')
            # Validate Lab availability before a power cycle loses the SRAM image.
            lab = find_vivado_lab() if args.program_mode == 'sram' else None
            shutdown_main()
            time.sleep(5)
            smoke_main(argparse.Namespace(power_action='on'))
            # /tmp may have been cleaned at boot; deploy a fresh workspace.
            remote = deploy(logs)
            if args.program_mode == 'sram':
                run_logged(dut_command(remote, 'prepare'), 30)
                run_logged(program_command(lab, 'program', bundle, logs, 'sram'), 180)
            run_logged(dut_command(remote, 'rescan'), 75)
        result['result'] = 'passed'
        log(f'PASS: PCIe ready; direct={result["direct"]}; recovery={result["recovery"]}')
    finally:
        if result['result'] != 'passed':
            BitstreamCache().invalidate()
        (logs / 'recovery.json').write_text(json.dumps(result, indent=2) + '\n')
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as stream:
                stream.write(f'PCIe: {result["result"]}; direct: {result["direct"]}; '
                             f'recovery: {result["recovery"]}\n')


def hardware_test_main():
    logs = Path('artifacts/hardware-test').resolve()
    logs.mkdir(parents=True, exist_ok=True)
    ssh = ssh_command()
    wait_ssh(ssh_command())
    components = ('fpga-gpu-driver', 'fpga-gpu-firmware', 'fpga-gpu-compiler')
    remote = deploy(logs, components)
    try:
        with capture_uart(remote, logs):
            limit = os.environ.get('FPGAGPU_DMA_CHANNEL_LIMIT', '2')
            if limit not in ('1', '2'):
                raise ValueError('DMA channel limit must be 1 or 2')
            command = shlex.join(['sudo', '-n', 'env', f'FPGAGPU_DMA_CHANNEL_LIMIT={limit}',
                                  'bash', f'{remote}/ci/hardware-test.sh'])
            run_logged(ssh + [command], 13800)
    finally:
        # Preserve remote logs even when a test or module load fails.
        with (logs / 'dut-results.tar.gz').open('wb') as output:
            result = subprocess.run(ssh + [f'sudo -n tar -czf - -C {shlex.quote(remote)} results'],
                                    stdout=output, timeout=600)
        if result.returncode:
            log(f'WARNING: DUT results collection failed; remote workspace: {remote}')
        # The workspace remains on B for inspection until its /tmp is cleaned.

    # Compact reports and SVGs for direct artifact access; raw data in DUT archive.
    names = ['dma-benchmark-environment.json'] + [
        'dma-dispatch/' + name for name in (
            'metadata.json', 'dma-dispatch-summary.md', 'dispatch-stage-summary.csv',
            'dispatch-phase-summary.csv', 'dispatch-gaps.csv', 'dispatch-requests.csv',
            'event-counts.json', 'representative-pairs.json', 'instrumentation-impact.json',
            'v2-timeline.svg', 'v3d1-timeline.svg', 'dma-dispatch.bt',
            'wakeup-pairs.csv', 'wakeup-summary.csv', 'wakeup-summary.md',
            'baseline/dma-reuse-summary.csv', 'baseline/dma-reuse-runs.csv',
            'traced/dma-reuse-summary.csv', 'traced/dma-reuse-runs.csv')]
    names += ['dma-reuse-p16-ch2/' + name for name in (
        'dma-reuse-summary.csv', 'dma-reuse-runs.csv', 'dma-reuse-summary.md')]
    names += [f'dma-dispatch-hist-{variant}/' + name
              for variant in ('v1', 'v2', 'v3')
              for name in ('metadata.json', 'histograms.txt',
                           'dispatch-stage-summary.csv', 'dispatch-stage-summary.json',
                           'dispatch-stage-summary.md')]
    with tarfile.open(logs / 'dut-results.tar.gz') as archive:
        for name in names:
            with archive.extractfile('results/' + name) as source:
                target = logs / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read())
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as stream:
            stream.write((logs / 'dma-reuse-p16-ch2/dma-reuse-summary.md').read_text() + '\n\n')
            for variant in ('v1', 'v2', 'v3'):
                stream.write((logs / f'dma-dispatch-hist-{variant}/dispatch-stage-summary.md').read_text() + '\n\n')
            stream.write((logs / 'dma-dispatch/dma-dispatch-summary.md').read_text())
            stream.write('\n' + (logs / 'dma-dispatch/wakeup-summary.md').read_text())
            stream.write('\nDownload the hardware-test artifact for measured timeline SVGs, per-request CSV and raw events.\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    smoke = commands.add_parser('smoke', help='Check power and SSH readiness')
    smoke.add_argument('--power-action', choices=['check', 'on', 'off'], default='on')
    commands.add_parser('shutdown', help='OS shutdown with Arduino forced-off fallback')
    commands.add_parser('hardware-test', help='Build and test driver/firmware on DUT B')
    bundle = commands.add_parser('verify-bundle', help='Verify local producer bundle')
    bundle.add_argument('directory', type=Path)
    bundle.add_argument('--source-sha', required=True)
    for name, help_text in [('load', 'Program FPGA using Vivado Lab'),
                            ('pcie-ready', 'Validate PCIe with one power-cycle fallback')]:
        command = commands.add_parser(name, help=help_text)
        command.add_argument('bundle', type=Path)
        command.add_argument('--source-sha', required=True)
        command.add_argument('--bin-sha256', required=True)
        command.add_argument('--program-mode', choices=['sram', 'flash'], default='sram',
                             help='flash erases/programs/verifies configuration memory and boots from it')
    args = parser.parse_args()
    if args.command == 'smoke':
        smoke_main(args)
    elif args.command == 'shutdown':
        shutdown_main()
    elif args.command == 'hardware-test':
        hardware_test_main()
    elif args.command == 'pcie-ready':
        pcie_ready_main(args)
    elif args.command == 'verify-bundle':
        verify(args.directory, args.source_sha)
    else:
        load_main(args)


if __name__ == '__main__':
    main()
