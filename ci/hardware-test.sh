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
if [[ -f ./test_gpc_frequency.py ]]; then
    run test_gpc_frequency 240 python3 ./test_gpc_frequency.py --output "$logs/gpc-frequency"
fi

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
    'gpc_frequency_hz': read(Path('/sys/class/fpgagpu_class/fpgagpu0/gpc_frequency_hz')),
    'iterations_per_worker': 32,
    'warmup_per_worker': 4,
    'benchmark_modes': ['sync', 'async-depth1', 'async-depth4'],
    'latency_scope': {'sync': 'complete ioctl', 'async': 'submit start through WAIT result'},
}
Path(sys.argv[2]).write_text(json.dumps(environment, indent=2) + '\n')
PY
if [[ -f "$root/ci/dma-batch.json" ]]; then
    run_stream dma-batch 1800 python3 -u "$root/ci/dma-batch.py" "$driver" "$logs" "$root/ci/dma-batch.json"
    exit 0
fi
run test_dma_channels 120 python3 ./test_dma_channels.py
cat /sys/class/fpgagpu_class/fpgagpu0/dma_channels > "$logs/dma-channels-smoke.log"
run test_dma_profile 240 python3 ./test_dma_profile.py
cat /sys/class/fpgagpu_class/fpgagpu0/dma_profile > "$logs/kernel-profile-smoke.log"
for variant in sync async-depth1 async-depth4; do
    options=()
    if [[ $variant == async-depth1 ]]; then options=(--async --depth 1); fi
    if [[ $variant == async-depth4 ]]; then options=(--async --depth 4); fi
    run "benchmark_dma-$variant" 120 ./benchmark_dma "${options[@]}" \
        --iterations 32 --warmup 4 --csv "$logs/dma-benchmark-$variant.csv"
    cat /sys/class/fpgagpu_class/fpgagpu0/dma_stats > "$logs/benchmark_dma-$variant-dma-stats.log"
done
run benchmark-comparison 30 python3 ./compare_dma_benchmark.py "$logs"
echo 'PASS: 60 DMA benchmark cases compared (performance recorded; correctness enforced)'
run_stream dma-matrix 1800 python3 -u ./run_dma_matrix.py --extra-processes 32,64 \
    --output "$logs/dma-matrix"

# Diagnose observer cost separately from the full all-features scaling matrix.
run_stream dma-feature-matrix 900 python3 -u ./run_dma_matrix.py \
    --processes 1,16 --sizes 4096,1048576 --depths 64 --modes h2c c2h duplex \
    --profile-modes stages locks pmon memory all --output "$logs/dma-feature-matrix"
