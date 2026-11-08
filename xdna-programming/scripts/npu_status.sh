#!/bin/bash
# NPU health and environment check for this box: device and driver, who holds hardware
# contexts, the NPU-using services, the Triton-XDNA sandbox toolchain, and machine load.
# Read-only. usage: bash npu_status.sh
TX=$HOME/src/Triton-XDNA
SB=$TX/sandbox
SP=$SB/lib/python3.13/site-packages
ok() { printf '  [ok]   %s\n' "$*"; }
bad() { printf '  [FAIL] %s\n' "$*"; }
note() { printf '  [..]   %s\n' "$*"; }

echo "== device and driver"
if [ -e /dev/accel/accel0 ]; then ok "/dev/accel/accel0 present"; else bad "no /dev/accel/accel0 (IOMMU off? see the npu-toggle skill)"; fi
if lsmod 2>/dev/null | grep -q '^amdxdna'; then ok "amdxdna module loaded"; else bad "amdxdna module not loaded"; fi
if grep -q 'amd_iommu=off' /proc/cmdline; then bad "kernel booted with amd_iommu=off (GPU-max mode): the NPU cannot probe"; else ok "IOMMU not disabled on the kernel command line"; fi

if [ -f /opt/xilinx/xrt/setup.sh ]; then
  source /opt/xilinx/xrt/setup.sh >/dev/null 2>&1
  timeout 20 xrt-smi examine 2>/dev/null | grep -E 'XRT|^\s+Version|amdxdna Version|NPU Firmware|\|\[' | sed 's/^/  /'
  echo "== hardware contexts per process (xrt-smi examine -r aie-partitions)"
  pids=$(timeout 20 xrt-smi examine -r aie-partitions 2>/dev/null | grep -E '^\s+\|[0-9]+ ' | awk -F'|' '{gsub(/ /,"",$2); print $2}')
  if [ -z "$pids" ]; then
    note "no hardware contexts open"
  else
    echo "$pids" | sort | uniq -c | while read -r n pid; do
      printf '  %3d contexts  pid %-8s %s\n' "$n" "$pid" "$(ps -o args= -p "$pid" 2>/dev/null | cut -c1-90)"
    done
    note "total $(echo "$pids" | wc -l) (the device ran out near ~32 in practice)"
  fi
else
  bad "/opt/xilinx/xrt/setup.sh missing (XRT not installed)"
fi

echo "== NPU-using services"
printf '  flm-serve (system):  %s\n' "$(systemctl is-active flm-serve 2>/dev/null)"
printf '  vllm-npu (user):     %s\n' "$(systemctl --user is-active vllm-npu 2>/dev/null)"

echo "== Triton-XDNA sandbox toolchain"
if [ -x "$SB/bin/python" ]; then
  ok "$("$SB/bin/python" --version 2>&1) at $SB (pyxrt needs 3.13)"
  for d in llvm_aie mlir_aie_no_rtti mlir_air triton_xdna; do
    v=$(ls -d "$SP"/${d}-*.dist-info 2>/dev/null | head -1 | sed "s|.*/${d}-||; s|.dist-info||")
    [ -n "$v" ] && note "$d $v" || bad "$d not installed"
  done
  t=$("$SB/bin/python" -c 'import torch; print(torch.__version__)' 2>/dev/null) && note "torch $t"
  [ -x "$SP/llvm-aie/bin/clang++" ] && ok "Peano: export PEANO_INSTALL_DIR=$SP/llvm-aie" || bad "no Peano clang++ under $SP/llvm-aie"
  [ -x "$SP/mlir_aie/bin/aiecc" ] && ok "aiecc: $SP/mlir_aie/bin/aiecc" || bad "aiecc missing"
  if [ -d "$TX/amd_triton_npu/backend" ]; then
    n=$(diff -rq "$TX/amd_triton_npu/backend" "$SP/triton/backends/amd_triton_npu" -x __pycache__ 2>/dev/null | wc -l)
    m=$(diff -rq "$TX/amd_triton_npu/language/npu" "$SP/triton/language/extra/npu" -x __pycache__ 2>/dev/null | wc -l)
    if [ "$n$m" = "00" ]; then ok "sandbox backend + tl.extra.npu == ~/src/Triton-XDNA ($(git -C "$TX" log --oneline -1 | cut -c1-60))"
    else note "sandbox differs from ~/src/Triton-XDNA: backend $n, language/npu $m entries (diff -rq to see; source at $(git -C "$TX" log --oneline -1 | cut -c1-50))"; fi
  fi
else
  bad "no sandbox venv at $SB"
fi

echo "== machine load"
note "loadavg $(cut -d' ' -f1-3 /proc/loadavg) on $(nproc) threads (measure when quiet; other sessions share the box)"
