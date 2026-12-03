# FPGA-GPU: Full-Stack GPGPU Accelerator on Xilinx Artix-7 FPGA

FPGA-GPU is an open-source, full-stack GPGPU accelerator designed for the Xilinx Artix-7 (XC7A200T) FPGA on the ALINX AX7A200B development platform. It integrates custom hardware RTL, baremetal RISC-V on-chip firmware, an LLVM-based compiler infrastructure, and a high-performance Linux kernel driver supporting Unified Virtual Memory (UVM) and direct Scatter-Gather PCIe DMA.

## Cloning & Initial Setup

```bash
git clone --recurse-submodules https://github.com/James-Lu-none/fpga-gpu.git
cd fpga-gpu
git submodule update --init --recursive
```

## Build & Quick Start Guide

ASIC physical-design exercises live in [asic-gpu](asic-gpu/README.md), a sibling
submodule that reads RTL from `fpga-gpu-hardware`. Its constraints, ORFS/OpenRAM
flows and generated outputs are separate from the FPGA implementation flow.

### 1. LLVM Compiler Toolchain Build

```bash
cd fpga-gpu-compiler
mkdir -p build && cd build
cmake .. -DCMAKE_BUILD_TYPE=Release
make -j$(nproc)

# Compile a sample kernel to machine code (.hex or .bin)
cd ..
./scripts/fpgagpu-clang -O2 examples/01_vec_add/vec_add.c -o vec_add.hex
```

### 2. Hardware RTL Synthesis & Bitstream Generation

```bash
cd fpga-gpu-hardware
vivado -mode batch -source scripts/implement.tcl
# Optional: generate bitstream from routed checkpoint
vivado -mode batch -source scripts/write_bitstream.tcl
```

### 3. Linux Kernel Driver Build & Installation

```bash
cd fpga-gpu-driver
make clean
make

sudo rmmod driver/fpgagpu_driver.ko
sudo insmod driver/fpgagpu_driver.ko queue_mode=0

sudo lspci -d 10ee:7021 -vvv
sudo dmesg | tail -n 20

sudo ./tests/test_dma
sudo ./tests/test_compute
```

### 4. RISC-V Firmware Compilation

```bash
cd fpga-gpu-firmware
make clean
make
sudo ./load_fw
```

### 5. Manual GPC Frequency Control

With the frequency-scaling image and C KMD, select 62.5 or 125 MHz on the host
connected to the board. PCIe/DMA and DDR clocks remain fixed. A write waits for
the matching interrupt completion, including hardware drain and rate verification.

```bash
cat /sys/class/fpgagpu_class/fpgagpu0/gpc_frequency_hz
echo 62500000 | sudo tee /sys/class/fpgagpu_class/fpgagpu0/gpc_frequency_hz
echo 125000000 | sudo tee /sys/class/fpgagpu_class/fpgagpu0/gpc_frequency_hz
cat /sys/class/fpgagpu_class/fpgagpu0/gpc_frequency_status
```

See [the frequency-control guide](fpga-gpu-hardware/scripts/FREQUENCY.md) for
the clock architecture, status units, failure handling, register ABI and tests.
This is fixed-voltage manual scaling; workload/energy comparison and an
automatic governor are separate follow-up work.
