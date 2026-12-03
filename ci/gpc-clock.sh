#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
# Run after ci/software.sh: the end-to-end CDC tests compare complete VRAM
# images against the shaders already validated against their CPU references.
settings=${VIVADO_SETTINGS:-/opt/Xilinx/2026.1/Vivado/settings64.sh}
if [[ -n $settings ]]; then
    set +u
    source "$settings"
    set -u
fi
export XILINXD_LICENSE_FILE=${XILINXD_LICENSE_FILE:-/opt/Xilinx/Xilinx.lic}
output=${FPGAGPU_CLOCK_OUTPUT:-"$PWD/artifacts/software/gpc-clock"}
mkdir -p "$output"
export FPGAGPU_CDC_OUTPUT="$output/axi"
export FPGAGPU_DOMAIN_OUTPUT="$output/shaders"
vivado -version > "$output/vivado-version.txt"
for test in gpc_cdc gpc_domain; do
    vivado -mode batch -notrace -source "fpga-gpu-hardware/scripts/check_$test.tcl" \
        -log "$output/$test.log" -journal "$output/$test.jou"
done
FPGAGPU_FREQUENCY_TEST=1 FPGAGPU_DOMAIN_OUTPUT="$output/frequency" \
    vivado -mode batch -notrace -source fpga-gpu-hardware/scripts/check_gpc_domain.tcl \
        -log "$output/gpc_frequency.log" -journal "$output/gpc_frequency.jou"
