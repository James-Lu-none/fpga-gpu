# FPGA testbench CI

1. Build and simulate on the `vivado` runner, implement and generate `top.bin`.
2. Power on B through Arduino on runner A and wait for SSH.
3. `load-bitstream`: verify the binary checksum, remove the unbound PCIe endpoint and program the selected Flash/SRAM target.
4. `pcie-ready`: rescan for 30 seconds and verify one `10ee:7021` endpoint, live config-space response, assigned BAR0/BAR1 and no bound driver. On readiness/SSH failure, capture available diagnostics and power-cycle B once, then verify again. SRAM mode reloads the same verified binary after the power cycle; Flash mode boots the programmed image.
5. `hardware-test`: build the compiler, firmware and driver on B; load firmware/module and run DMA IRQ/recovery, async queue/quota/reap, concurrent DMA, OpenCL and unbind/rebind tests. Then run four sizes and five direction/contention scenarios in sync, async-depth1 and async-depth4 modes (60 benchmark cases). Correctness, IRQ delivery and resource release are gates; performance is recorded without a speed threshold.
6. Collect UART, dmesg and test results; unload the module and shut B down after success or failure. Multiple devices or an already-bound driver fail without automatic recovery.

- A uses `/dev/ttyACM0` at 9600 baud and `/opt/Xilinx/2026.1/Vivado_Lab/settings64.sh`.
- SSH uses `/home/github-runner/.ssh/pve-core` and `user@10.0.0.7`; B needs passwordless sudo and running-kernel headers.
- B captures `/dev/ttyUSB0` at 115200 baud. Close other serial monitors.
- `ci/testbench.py` handles A-side control, deployment and evidence collection. `ci/dut.py` handles B PCIe/UART operations; `ci/hardware-test.sh` builds and tests on B.
- Hardware reports are uploaded on success and failure as `hardware-test-reports-ATTEMPT`. `dut-results.tar.gz` includes the benchmark CSV, log, environment metadata, DMA stats and dmesg. Local copies remain at `/home/github-runner/ci-artifacts/OWNER/REPO/RUN/ATTEMPT/KIND`; deployed B workspaces remain under `/tmp/fpgagpu-ci.*`.
- `pcie-ready/pcie.log` and `recovery.json` preserve the direct result and fallback outcome. Actions step summary also reports whether a power cycle was needed.
- See `changelog.md` for root causes, archived diagnostics and review bases.
- Driver tests and benchmark source stay in `fpga-gpu-driver/tests/`; see its `README.md` for metrics, VRAM ranges and manual commands. RTL simulation stays in `fpga-gpu-hardware/sim/`.
- Successful reports include three raw CSV files plus a comparison CSV/Markdown table, also shown in the Actions job summary. Comparisons require identical workload/sample counts. Async submit-to-reap latency includes queueing; process CPU time excludes the kernel worker and is not a total CPU-cost comparison.

## Process scaling matrix

Focused `test/hw**` branches can include `ci/dma-batch.json` to select fixed
operations per process and repeat bare runs. This bypasses the default profiled
matrix/thread comparison after functional regressions. `ci/dma-batch.py` verifies
every recorded KMD/UAPI source hash against `tests/dma-kernel-reference.json` and
archives compiler, shared benchmark-source hashes and configuration. Historical
sync-only branches skip unsupported async/profiling tests; they retain the real
IRQ, DMA, OpenCL and unbind/rebind regressions.

Submission time ends at the latest final successful ioctl return among the N
processes. Full-batch time ends after all N*M operations complete/reap. Old sync
returns mean completed, while new SUBMIT returns mean accepted. Both endpoints,
remaining drain and actual backpressure are recorded; total throughput remains
bytes divided by full-batch time. See the driver's `tests/DMA_BATCH.md`.

After downloading both `hardware-test-reports` artifacts:

```sh
python3 ci/compare-dma-batches.py artifacts/dma-batch-old artifacts/dma-batch-new \
  --output artifacts/dma-batch-comparison
```

The comparison rejects incomplete matrices, changed N/M/bytes, profiling enabled
on one side, changed harness/compiler or different recorded kernel/PCIe/CPU
settings. CSV retains every repetition. Markdown compares medians of batch
submission and completion separately, including new sync as a regression control.
An earlier submission endpoint does not establish higher DMA throughput.

Hardware CI additionally runs 456 fixed-byte matrix cells with independent device
contexts: 1/2/4/8/16 processes at 256 B, 4 KiB and 1 MiB, plus 32/64 processes at
256 B and 4 KiB. All cells transfer exactly 32 MiB total across the processes.
Each direction mode (H2C/C2H/duplex) runs synchronously and at async depths 1/8/64,
paired with profiling off/on. Requested depth can be limited by work per process
or pinned-memory budgets; reports preserve actual slots and peak occupancy.

`dma-matrix/` in the hardware artifact contains aggregate/per-PID/per-CPU CSV,
native kernel lock contention, ioctl/completion/queue timing, raw hardware PMON,
metadata, all cell results and a Markdown summary. Per-cell logs remain in
`dut-results.tar.gz`. The summary separates bare performance from instrumented
diagnostics and reports the profiling time change. Lost/invalid measurements,
payload errors, missing IRQs, new DMA errors/timeouts or unreleased resources
fail the run. Throughput has no speed threshold.

The matrix has a 30-minute limit; its child process groups are terminated on
failure before module unload. Hardware-test SSH and job limits allow additional
build, regression and artifact-collection time. Metric definitions, limitations
and larger/repeated manual grids are in
[`fpga-gpu-driver/tests/DMA_MATRIX.md`](../fpga-gpu-driver/tests/DMA_MATRIX.md).

## Fixed-bitstream reuse

The fast workflow keeps `last-prepared.bin` below
`LOCAL_ARTIFACT_ROOT/OWNER/REPO/bitstream-cache/` on the Vivado runner. The
testbench runner separately stores the last successfully programmed and verified
Flash binary in a target-specific subdirectory. An identical SHA-256 skips the
entire `load-bitstream` job and proceeds from power-on directly to `pcie-ready`.
This trusts the recorded Flash contents; there is no extra board-image query.

Programming invalidates the old record first and publishes a new one only after
successful Flash erase/write/verify/boot. PCIe readiness failure invalidates it.
SRAM runs always program. `force_reprogram` bypasses reuse when requested; after
manual Flash programming, use that input or delete the corresponding cached
`last-flash.bin`. All workflows share the existing exclusive testbench reservation.

B build dependencies:

```bash
sudo apt-get install build-essential cmake clang-18 llvm-18-dev zlib1g-dev libzstd-dev \
  gcc-riscv64-unknown-elf binutils-riscv64-unknown-elf linux-headers-$(uname -r) kmod
```

## DMA observability

The default matrix now also exports `memory.csv` and `tradeoffs.csv`/`.md`.
A separate 144-cell `dma-feature-matrix/` compares bare runs with stages, locks,
PMON, memory and all features independently at 1/16 processes, 4 KiB/1 MiB,
sync/async-depth64 and H2C/C2H/duplex. The reports distinguish diagnostic overhead
from bare async-versus-sync throughput, submission time and memory costs.
Pinned references, user RSS/PSS, mappings, quota and requested kernel bytes are
separate views with overlap; the driver documentation defines their boundaries.
The hardware profiling smoke test checks all five modes and failed-request
resource cleanup. These reports are collected into the real workflow artifact.
