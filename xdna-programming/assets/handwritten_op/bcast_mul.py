"""Hand-written NPU op skeleton: build, run, verify and time y = x * w on all 32 cores.

The plumbing of the production ops (Triton-XDNA's tl.extra.npu.conv3x3 / qwen3_stack)
with a trivial computation, as a known-good starting point:

  1. the per-core kernel (bcast_mul_kernel.cc) compiled by Peano, cached by content
  2. the IRON design (bcast_mul_design.py) built by aiecc in a SUBPROCESS, cached
  3. loaded once with pyxrt (one hardware context, kept), buffers allocated once
  4. checked against the CPU, then timed: the launch alone and the CPU doing the same

    source ~/src/Triton-XDNA/npu-env.sh
    python bcast_mul.py [--iters 16] [--format xclbin|elf] [--reps 20]

Exit status 0 when the NPU result matches. An elementwise op like this one is
bandwidth-bound and loses to the CPU; the numbers it prints show why only work with
high arithmetic intensity, or whole fused blocks, belong on the NPU.
"""

import argparse
import hashlib
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import numpy as np
import torch

HERE = Path(__file__).resolve().parent
KERNEL_SOURCE = HERE / "bcast_mul_kernel.cc"
DESIGN_SOURCE = HERE / "bcast_mul_design.py"
NCOL, NROW = 8, 4
CACHE = Path(
    os.environ.get("XDNA_SKELETON_CACHE")
    or Path.home() / ".cache" / "xdna_skeleton" / "bcast_mul"
)


def peano_root():
    return os.environ.get("PEANO_INSTALL_DIR") or str(
        Path(sysconfig.get_paths()["purelib"]) / "llvm-aie"
    )


def toolchain():
    """Versions of the compilers, part of every cache key."""
    vers = []
    for dist in ("llvm-aie", "mlir_aie_no_rtti", "mlir_aie"):
        try:
            vers.append(f"{dist}={importlib.metadata.version(dist)}")
        except importlib.metadata.PackageNotFoundError:
            pass
    return ";".join(vers)


def key(*parts):
    h = hashlib.sha256()
    for p in parts:
        h.update(p if isinstance(p, bytes) else str(p).encode())
    return h.hexdigest()[:16]


def kernel_object(tile):
    defs = [f"-DTILE_ELEMS={tile}"]
    obj = CACHE / f"bcast_mul_{key(KERNEL_SOURCE.read_bytes(), defs, toolchain())}.o"
    if not obj.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        tmp = f"{obj}.{os.getpid()}.tmp"
        include = Path(peano_root()).parent / "mlir_aie" / "include"
        cmd = [
            os.path.join(peano_root(), "bin", "clang++"),
            "-O2",
            "-std=c++20",
            "--target=aie2p-none-unknown-elf",
            "-DNDEBUG",
            "-Wno-deprecated-declarations",
            f"-I{include}",
            "-fstack-size-section",  # frame sizes, so aiecc can size each core's stack
            "-D__AIE_API_AIE_ADF_HPP__",  # skip the ADF graph headers
            *defs,
            "-c",
            str(KERNEL_SOURCE),
            "-o",
            tmp,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"kernel build failed:\n{r.stderr[-4000:]}")
        os.replace(tmp, obj)
    return str(obj)


def design_artifacts(iters, tile, fmt):
    """Build the design in a subprocess (cached); returns the output directory."""
    obj = kernel_object(tile)
    params = dict(ITERS=iters, TILE=tile, obj=obj, format=fmt)
    out = CACHE / f"design_{key(DESIGN_SOURCE.read_bytes(), json.dumps(params, sort_keys=True), toolchain())}"
    done = out / ("op.elf" if fmt == "elf" else "final.xclbin")
    if not done.exists():
        tmp = f"{out}.{os.getpid()}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        t = time.time()
        r = subprocess.run(
            [sys.executable, str(DESIGN_SOURCE), json.dumps(params), tmp],
            capture_output=True,
            text=True,
            env=dict(os.environ, PEANO_INSTALL_DIR=peano_root()),
            cwd=os.path.dirname(obj),
        )
        if r.returncode:
            sys.exit(f"design build failed:\n{(r.stdout + r.stderr)[-6000:]}")
        shutil.rmtree(out, ignore_errors=True)
        os.replace(tmp, out)
        print(f"built {fmt} in {time.time() - t:.1f} s: {out}")
    return out


class XclbinProgram:
    """xclbin + instruction stream: the PDI loads with the context, ~0.1 ms per run back
    to back, but switching between two contexts costs 1-2 ms."""

    def __init__(self, out):
        import pyxrt

        self.dev = pyxrt.device(0)
        self.xclbin = pyxrt.xclbin(str(out / "final.xclbin"))
        self.dev.register_xclbin(self.xclbin)
        self.ctx = pyxrt.hw_context(self.dev, self.xclbin.get_uuid())
        self.kernel = pyxrt.kernel(self.ctx, self.xclbin.get_kernels()[0].get_name())
        insts = np.fromfile(out / "insts.bin", dtype=np.uint32)
        self.insts = pyxrt.bo(
            self.dev, insts.nbytes, pyxrt.bo.cacheable, self.kernel.group_id(1)
        )
        self.insts.write(insts.view(np.uint8), 0)
        self.insts.sync(pyxrt.xclBOSyncDirection.XCL_BO_SYNC_BO_TO_DEVICE)
        self.ninsts = insts.nbytes

    def bo(self, nbytes, arg):
        import pyxrt

        b = pyxrt.bo(self.dev, nbytes, pyxrt.bo.host_only, self.kernel.group_id(3 + arg))
        return b, np.frombuffer(b.map(), dtype=np.uint8, count=nbytes)

    def run(self, *bos):
        import pyxrt

        state = self.kernel(3, self.insts, self.ninsts, *bos).wait()
        if state != pyxrt.ert_cmd_state.ERT_CMD_STATE_COMPLETED:
            raise RuntimeError(f"run ended in {state}")


class ElfProgram:
    """Full ELF: every run reloads the PDI (0.2-0.4 ms), but several designs merged into
    one ELF share one context and switch without the context switch."""

    def __init__(self, out):
        import pyxrt

        self.dev = pyxrt.device(0)
        self.elf = pyxrt.elf(str(out / "op.elf"))
        self.ctx = pyxrt.hw_context(self.dev, self.elf)
        self.kernel = pyxrt.ext.kernel(self.ctx, (out / "kernel.txt").read_text().strip())

    def bo(self, nbytes, arg):
        import pyxrt

        b = pyxrt.bo(self.dev, nbytes, pyxrt.bo.host_only, 0)
        return b, np.frombuffer(b.map(), dtype=np.uint8, count=nbytes)

    def run(self, *bos):
        import pyxrt

        run = pyxrt.run(self.kernel)
        for i, b in enumerate(bos):
            run.set_arg(i, b)
        run.start()
        state = run.wait()
        if state != pyxrt.ert_cmd_state.ERT_CMD_STATE_COMPLETED:
            raise RuntimeError(f"run ended in {state}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--iters", type=int, default=16, help="tiles per core per launch")
    ap.add_argument("--tile", type=int, default=2048, help="bf16 values per tile")
    ap.add_argument("--format", choices=("xclbin", "elf"), default="xclbin")
    ap.add_argument("--reps", type=int, default=20)
    args = ap.parse_args()

    import pyxrt

    out = design_artifacts(args.iters, args.tile, args.format)
    prog = (ElfProgram if args.format == "elf" else XclbinProgram)(out)
    n = NCOL * NROW * args.iters * args.tile
    torch.manual_seed(0)
    # stream-major layouts: x [NCOL][ITERS][NROW][TILE] (column c's run is contiguous)
    x = torch.randn(NCOL, args.iters, NROW, args.tile).to(torch.bfloat16)
    w = torch.randn(NCOL, args.tile).to(torch.bfloat16)

    to_dev = pyxrt.xclBOSyncDirection.XCL_BO_SYNC_BO_TO_DEVICE
    from_dev = pyxrt.xclBOSyncDirection.XCL_BO_SYNC_BO_FROM_DEVICE
    xb, xv = prog.bo(2 * n, 0)
    wb, wv = prog.bo(2 * NCOL * args.tile, 1)
    yb, yv = prog.bo(2 * n, 2)
    xv[:] = x.view(torch.uint8).flatten().numpy()
    wv[:] = w.view(torch.uint8).flatten().numpy()
    yv[:] = 0
    for b in (xb, wb, yb):
        b.sync(to_dev)  # the NPU does not snoop the CPU's caches

    prog.run(xb, wb, yb)
    yb.sync(from_dev)
    y = torch.from_numpy(yv.copy()).view(torch.bfloat16).reshape(x.shape).float()
    ref = x.float() * w.float()[:, None, None, :]
    err = ((y - ref).norm() / ref.norm()).item()
    exact = (y.to(torch.bfloat16) == ref.to(torch.bfloat16)).float().mean().item()
    ok = err < 1e-2
    print(f"{'PASS' if ok else 'FAIL'}: rel err {err:.2e}, {100 * exact:.1f}% equal to "
          f"round-to-nearest bf16")  # fmt: skip

    def median_ms(fn):
        ts = []
        for _ in range(args.reps):
            t = time.perf_counter()
            fn()
            ts.append(time.perf_counter() - t)
        return sorted(ts)[len(ts) // 2] * 1e3

    npu = median_ms(lambda: prog.run(xb, wb, yb))
    wide, yc = w[:, None, None, :], torch.empty_like(x)
    cpu = median_ms(lambda: torch.mul(x, wide, out=yc))
    mb = 2 * (2 * n + NCOL * args.tile) / 1e6
    print(f"NPU launch {npu:.3f} ms ({mb / npu:.1f} GB/s), CPU torch.mul {cpu:.3f} ms "
          f"({mb / cpu:.1f} GB/s, cache-warm); {n} values, {args.format}, "
          f"median of {args.reps}, loadavg {open('/proc/loadavg').read().split()[0]}")  # fmt: skip
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
