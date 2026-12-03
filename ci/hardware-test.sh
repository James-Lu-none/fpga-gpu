#!/usr/bin/env bash
# Run on DUT B from a deployed checkout: sudo bash ci/hardware-test.sh
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
logs="$root/results"
mkdir -p "$logs"
driver="$root/fpga-gpu-driver"
firmware="$root/fpga-gpu-firmware"
compiler="$root/fpga-gpu-compiler"
jobs=$(nproc)
kdir="/lib/modules/$(uname -r)/build"
loaded=0
resource=
legacy_dma=0
if [[ -f "$root/ci/dma-batch.json" ]]; then
    legacy_dma=$(python3 -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["legacy_sync"]))' "$root/ci/dma-batch.json")
fi
export FPGAGPU_COMPILER_DIR="$compiler" LD_LIBRARY_PATH="$driver/umd"

run() {
    local name=$1 limit=$2 rc
    shift 2
    echo "RUN: $name: $*"
    if timeout --kill-after=5 "$limit" "$@" > "$logs/$name.log" 2>&1; then
        echo "PASS: $name"
    else
        rc=$?
        echo "FAIL: $name (exit=$rc)"
        tail -c 8192 "$logs/$name.log"
        return "$rc"
    fi
}

# Long matrices keep their per-cell progress visible in Actions and on the DUT.
run_stream() {
    local name=$1 limit=$2 rc
    shift 2
    echo "RUN: $name: $*"
    if timeout --kill-after=30 "$limit" "$@" 2>&1 | tee "$logs/$name.log"; then
        echo "PASS: $name"
    else
        rc=$?
        echo "FAIL: $name (exit=$rc)"
        return "$rc"
    fi
}

finish() {
    local rc=$? unload_rc=0
    trap - EXIT
    set +e
    timeout --kill-after=5 15 dmesg --color=never > "$logs/dmesg-after.log" 2>&1
    if [[ -r /sys/class/fpgagpu_class/fpgagpu0/dma_stats ]]; then
        cat /sys/class/fpgagpu_class/fpgagpu0/dma_stats > "$logs/dma-stats-final.log"
    fi
    find "$driver/tests" -maxdepth 1 -type f \( -name '*_cpu.bin' -o -name '*_gpu.bin' \) -exec cp {} "$logs/" \;
    if (( loaded )); then
        run module-unload 30 rmmod fpgagpu_driver
        unload_rc=$?
        if (( rc == 0 )); then rc=$unload_rc; fi
    fi
    echo "SUMMARY: hardware tests exit=$rc; results=$logs"
    exit "$rc"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

tools=(make gcc insmod rmmod dmesg timeout g++ cmake clang-18
       riscv64-unknown-elf-gcc riscv64-unknown-elf-objcopy riscv64-unknown-elf-objdump)
[[ -d /usr/lib/llvm-18/lib/cmake/llvm ]] || { echo 'ERROR: Require LLVM 18 development files.'; exit 1; }
for tool in "${tools[@]}"; do
    command -v "$tool" > /dev/null || { echo "ERROR: Missing DUT dependency: $tool"; exit 1; }
done
[[ -d $kdir ]] || { echo "ERROR: Require running-kernel headers at $kdir"; exit 1; }
[[ ! -d /sys/module/fpgagpu_driver ]] || { echo 'ERROR: fpgagpu_driver is already loaded.'; exit 1; }
resource=$(python3 "$root/ci/dut.py" device)
run dmesg-before 15 dmesg --color=never
run compiler-configure 300 cmake -S "$compiler" -B "$compiler/build" \
    -DCMAKE_BUILD_TYPE=Release -DLLVM_DIR=/usr/lib/llvm-18/lib/cmake/llvm -DBUILD_TESTING=OFF
run compiler-build 600 cmake --build "$compiler/build" --parallel "$jobs"
run firmware-build 300 make -C "$firmware" -j"$jobs"
run driver-build 300 make -C "$driver" -j"$jobs" KDIR="$kdir"
if (( ! legacy_dma )); then
    run benchmark-report-unit 30 python3 -m unittest discover -s "$driver/tests" -p test_compare_dma_benchmark.py
fi
run topology-report-unit 30 python3 -m unittest discover -s "$driver/tests" -p test_dma_topology.py
run matrix-report-unit 30 python3 -m unittest discover -s "$driver/tests" -p test_dma_matrix.py
run observability-unit 30 python3 -m unittest discover -s "$driver/tests" -p test_dma_observability.py
run batch-report-unit 30 python3 -m unittest discover -s "$driver/tests" -p test_dma_submission.py
cd "$firmware"
run firmware-load 90 ./load_fw "$resource"
module_options=(queue_mode=0)
if (( ! legacy_dma )); then
    module_options+=(dma_channel_limit="${FPGAGPU_DMA_CHANNEL_LIMIT:-2}")
fi
run module-load 30 insmod "$driver/driver/fpgagpu_driver.ko" "${module_options[@]}"
loaded=1
for ((attempt=0; attempt<50; attempt++)); do
    [[ -e /dev/fpgagpu0 ]] && break
    sleep 0.2
done
[[ -e /dev/fpgagpu0 && -e ${resource%/resource0}/driver ]] || {
    echo 'ERROR: Driver did not bind/create /dev/fpgagpu0.'; exit 1;
}
cd "$driver/tests"
tests=(test_dma_irq)
if (( ! legacy_dma )); then tests+=(test_dma_async); fi
tests+=(test_dma test_opencl_buffer_copy test_opencl_vector_add test_opencl_matmul \
        test_opencl_matmul_occupancy test_opencl_branch_divergence test_dma_unbind)
for test in "${tests[@]}"; do
    run "$test" 120 "./$test"
    cat /sys/class/fpgagpu_class/fpgagpu0/dma_stats > "$logs/$test-dma-stats.log"
done
echo "PASS: ${#tests[@]} hardware tests completed"

# Preserve the environment alongside metrics; PCIe link differences affect bandwidth.
python3 - "$resource" "$logs/dma-benchmark-environment.json" <<'PY'
import json
import os
import platform
from pathlib import Path
import sys

pci = Path(sys.argv[1]).parent
def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None

topology_text = read(Path('/sys/class/fpgagpu_class/fpgagpu0/dma_channels'))
topology = dict(field.split('=', 1) for field in topology_text.splitlines()[0].split()) if topology_text else None
environment = {
    'kernel': platform.release(),
    'architecture': platform.machine(),
    'logical_cpus': os.cpu_count(),
    'cpu0_governor': read(Path('/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor')),
    'pci_device': pci.name,
    'pci_device_id': read(pci / 'device'),
    'dma_channels': {key: int(topology[key]) for key in
        ('h2c_channels', 'c2h_channels', 'h2c_usable', 'c2h_usable')} if topology else None,
    'dma_channel_limit': read(Path('/sys/module/fpgagpu_driver/parameters/dma_channel_limit')),
    'pci_link_speed': read(pci / 'current_link_speed'),
    'pci_link_width': read(pci / 'current_link_width'),
    'iterations_per_worker': 32,
    'warmup_per_worker': 4,
    'benchmark_modes': ['sync-polling-coarse', 'sync-irq-coarse'],
    'latency_scope': {'sync': 'complete ioctl', 'async': 'submit start through WAIT result'},
}
Path(sys.argv[2]).write_text(json.dumps(environment, indent=2) + '\n')
PY
if [[ -f "$root/ci/dma-batch.json" ]]; then
    run_stream dma-batch 1800 python3 -u "$root/ci/dma-batch.py" "$driver" "$logs" "$root/ci/dma-batch.json"
    exit 0
fi
# Dedicated completion-mode ablation; no FPGA reconfiguration.
# Keep normal regression tests above. Verify the exact topology for every arm.
run test_dma_channels 120 python3 ./test_dma_channels.py
cat /sys/class/fpgagpu_class/fpgagpu0/dma_channels > "$logs/dma-channels-smoke.log"
run test_dma_profile 240 python3 ./test_dma_profile.py
cat /sys/class/fpgagpu_class/fpgagpu0/dma_profile > "$logs/kernel-profile-smoke.log"
# Four matched rounds, AB/BA/BA/AB to balance module-load order.
# Both modes use private requests, coarse per-engine locking and the same four engines.
for round in 1 2 3 4; do
    if [[ $round == 1 || $round == 4 ]]; then
        variants=(polling irq)
    else
        variants=(irq polling)
    fi
    for variant in "${variants[@]}"; do
        polling=0
        if [[ $variant == polling ]]; then polling=1; fi
        label="dma-completion-r${round}-${variant}"
        run "$label-unload" 30 rmmod fpgagpu_driver
        loaded=0
        run "$label-load" 30 insmod "$driver/driver/fpgagpu_driver.ko" \
            queue_mode=0 dma_channel_limit=2 dma_coarse_locking=1 dma_polling="$polling"
        loaded=1
        for ((attempt=0; attempt<50; attempt++)); do
            [[ -e /dev/fpgagpu0 ]] && break
            sleep 0.2
        done
        [[ -e /dev/fpgagpu0 && -e ${resource%/resource0}/driver ]]
        python3 - "$resource" "$polling" "$logs/$label-topology.json" <<'PY'
import json
from pathlib import Path
import sys
pci = Path(sys.argv[1]).parent
params = Path('/sys/module/fpgagpu_driver/parameters')
topology = dict(field.split('=', 1) for field in
    Path('/sys/class/fpgagpu_class/fpgagpu0/dma_channels').read_text().splitlines()[0].split())
width = (pci / 'current_link_width').read_text().strip()
speed = (pci / 'current_link_speed').read_text().strip()
coarse = (params / 'dma_coarse_locking').read_text().strip()
assert width == '2' and speed.startswith('5.0 GT/s'), (width, speed)
assert all(int(topology[k]) == 2 for k in
    ('h2c_channels', 'c2h_channels', 'h2c_usable', 'c2h_usable')), topology
polling = (params / 'dma_polling').read_text().strip()
assert coarse == 'Y', coarse
assert polling == ('Y' if sys.argv[2] == '1' else 'N'), polling
Path(sys.argv[3]).write_text(json.dumps(dict(width=width, speed=speed,
    coarse=coarse, polling=polling, topology=topology), indent=2) + '\n')
PY
        run "$label-smoke" 120 ./test_dma
        # Longer large-transfer cells improve coarse system CPU tick accounting.
        run_stream "$label-small" 240 python3 -u ./run_dma_matrix.py \
            --sync-only --processes 1,4,16 --sizes 256,4096 \
            --modes h2c c2h duplex --total-bytes 33554432 --profile-modes all \
            --repeats 1 --seed "$round" --output "$logs/$label-small"
        run_stream "$label-large" 240 python3 -u ./run_dma_matrix.py \
            --sync-only --processes 1,4,16 --sizes 1048576 \
            --modes h2c c2h duplex --total-bytes 268435456 --profile-modes all \
            --repeats 1 --seed "$round" --output "$logs/$label-large"
    done
done
python3 - "$logs" <<'PY'
import csv
import json
from pathlib import Path
import statistics
import sys

root = Path(sys.argv[1])
samples = {}
for rnd in range(1, 5):
    for variant in ('polling', 'irq'):
        for size_group in ('small', 'large'):
            directory = root / f'dma-completion-r{rnd}-{variant}-{size_group}'
            metadata = json.loads((directory / 'metadata.json').read_text())
            assert metadata['dma_polling'] == ('Y' if variant == 'polling' else 'N')
            assert metadata['dma_coarse_locking'] == 'Y'
            hz = metadata['clock_ticks_per_second']
            for line in (directory / 'results.jsonl').read_text().splitlines():
                row = json.loads(line)
                c = row['config']
                if c['profiled']:
                    continue
                assert c['polling'] == (variant == 'polling')
                key = (c['processes'], c['bytes'], c['mode'])
                values = samples.setdefault(key, {}).setdefault(variant, {})
                assert rnd not in values
                operations = c['total_bytes'] // c['bytes']
                cpu = row['cpu']['cpus']['cpu']
                # Absolute aggregate non-idle execution core-time, not utilization %.
                # Excludes idle, iowait and steal; not driver-attributed CPU time.
                active_us = None
                if cpu['ticks'] and not cpu['decreased_fields']:
                    active_us = cpu['ticks'] / hz * 1e6 * sum(
                        cpu['percent'][k] for k in ('user','nice','system','hardirq','softirq')) / 100
                values[rnd] = dict(mib_s=row['aggregate_mib_s'],
                    p95_us=row['latency_p95_ns'] / 1000,
                    caller_cpu_us_per_op=(row['user_us'] + row['system_us']) / operations,
                    system_active_us_per_op=active_us / operations if active_us is not None else None,
                    wall_ms=row['wall_ns'] / 1e6,
                    voluntary_per_op=row['voluntary'] / operations,
                    involuntary_per_op=row['involuntary'] / operations)
assert len(samples) == 27
metrics = ['mib_s','p95_us','caller_cpu_us_per_op','system_active_us_per_op',
           'wall_ms','voluntary_per_op','involuntary_per_op']
fields = ['processes','bytes','direction','total_bytes'] + [
    f'{v}_{m}' for v in ('polling','irq') for m in metrics] + [
    'throughput_speedup_irq_over_polling','caller_cpu_reduction_pct']
lines = ['# DMA polling versus IRQ completion', '',
         'Same Gen2 x2 bitstream, two channels per direction, coarse per-engine lock and private request allocation.',
         'Four matched rounds, AB/BA/BA/AB. Bare medians; 32 MiB for small requests and 256 MiB for 1 MiB requests.',
         'Caller CPU time includes user and system rusage; whole-system active core-time includes unrelated activity and coarse IRQ tick accounting. Neither measures energy.',
         '', '| N | Bytes | Mode | Poll MiB/s | IRQ MiB/s | Poll CPU us/op | IRQ CPU us/op | CPU reduction |',
         '|---:|---:|---|---:|---:|---:|---:|---:|']
def median(rows, key):
    values = [v[key] for v in rows.values()]
    return statistics.median(values) if all(v is not None for v in values) else None
with (root / 'dma-completion-comparison.csv').open('w') as stream:
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    for (n, size, mode), variants in sorted(samples.items()):
        assert all(set(variants[v]) == {1,2,3,4} for v in ('polling','irq'))
        a,b = ({m:median(variants[v],m) for m in metrics} for v in ('polling','irq'))
        reduction = (1-b['caller_cpu_us_per_op']/a['caller_cpu_us_per_op'])*100 if a['caller_cpu_us_per_op'] else None
        row = dict(processes=n, bytes=size, direction=mode,
                   total_bytes=268435456 if size == 1048576 else 33554432,
                   throughput_speedup_irq_over_polling=b['mib_s']/a['mib_s'],
                   caller_cpu_reduction_pct=reduction)
        for v, values in (('polling',a),('irq',b)):
            row.update({f'{v}_{m}': val for m,val in values.items()})
        writer.writerow(row)
        reduction_text = f'{reduction:.1f}%' if reduction is not None else 'N/A'
        lines.append(f"| {n} | {size} | {mode} | {a['mib_s']:.2f} | {b['mib_s']:.2f} | {a['caller_cpu_us_per_op']:.2f} | {b['caller_cpu_us_per_op']:.2f} | {reduction_text} |")
(root / 'dma-completion-comparison.md').write_text('\n'.join(lines) + '\n')
PY
