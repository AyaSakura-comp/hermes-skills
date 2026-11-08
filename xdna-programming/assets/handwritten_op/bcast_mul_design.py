"""IRON design of the hand-written skeleton op (bcast_mul): y = x * w on all 32 cores.

Run as a script in its own process -- mlir-aie's MLIR bindings and mlir-air's (which a
process that imported Triton-XDNA has loaded) cannot share an interpreter:

    python bcast_mul_design.py '{"ITERS": 16, "TILE": 2048, "obj": "/abs/kernel.o",
                                 "format": "xclbin"}' OUTDIR

writes OUTDIR/final.xclbin + OUTDIR/insts.bin ("xclbin"), or OUTDIR/op.elf +
kernel.txt + design.mlir ("elf", a full ELF that configures the array itself).

Data movement (the pattern of the GEMM designs, with a trivial kernel):
  x   column c's stream -> memtile c -> split, one tile per core (4 MM2S channels)
  w   one tile per column -> memtile c -> broadcast to the column's 4 cores (1 channel)
  y   the column's 4 cores -> memtile c -> joined, one stream back (4 S2MM, 1 MM2S)
A memtile has 6 MM2S and 6 S2MM channels: this uses 5 + 5. A third split operand
would not fit -- merge operands into one object, or broadcast instead of split.

DDR layouts are stream-major: column c's x and y are one contiguous run each, so
every shim transfer is a single linear run.
"""

import json
import os
import sys

import numpy as np

NCOL, NROW = 8, 4


def bcast_mul(*, ITERS, TILE, obj):
    from ml_dtypes import bfloat16

    import aie.iron as iron
    from aie.helpers.taplib import TensorAccessPattern
    from aie.iron import Kernel, ObjectFifo, Program, Runtime, Worker
    from aie.iron.controlflow import range_
    from aie.iron.device import Tile

    bf = np.dtype[bfloat16]
    tile_ty = np.ndarray[(TILE,), bf]
    quad_ty = np.ndarray[(NROW * TILE,), bf]
    kernel = Kernel("bcast_mul_bf16", obj, [tile_ty, tile_ty, tile_ty])

    x3 = [ObjectFifo(quad_ty, depth=2, name=f"x3_{c}") for c in range(NCOL)]
    x1 = [
        x3[c]
        .cons()
        .split(
            [r * TILE for r in range(NROW)],
            obj_types=[tile_ty] * NROW,
            names=[f"x1_{c}_{r}" for r in range(NROW)],
            depths=[2] * NROW,
            tile=Tile(c, 1),
        )
        for c in range(NCOL)
    ]
    w3 = [ObjectFifo(tile_ty, depth=1, name=f"w3_{c}") for c in range(NCOL)]
    w1 = [
        w3[c].cons().forward(obj_type=tile_ty, depth=1, name=f"w1_{c}", tile=Tile(c, 1))
        for c in range(NCOL)
    ]
    y3 = [ObjectFifo(quad_ty, depth=2, name=f"y3_{c}") for c in range(NCOL)]
    y1 = [
        y3[c]
        .prod()
        .join(
            [r * TILE for r in range(NROW)],
            obj_types=[tile_ty] * NROW,
            names=[f"y1_{c}_{r}" for r in range(NROW)],
            depths=[2] * NROW,
            tile=Tile(c, 1),
        )
        for c in range(NCOL)
    ]

    def body(xf, wf, yf, k):
        w = wf.acquire(1)  # held for the whole launch
        for _ in range_(ITERS):  # range_, not range: a loop in the core program
            x = xf.acquire(1)
            y = yf.acquire(1)
            k(x, w, y)
            xf.release(1)
            yf.release(1)
        wf.release(1)

    workers = [
        Worker(
            body,
            [x1[c][r].cons(), w1[c].cons(), y1[c][r].prod(), kernel],
            tile=Tile(c, 2 + r),
        )
        for c in range(NCOL)
        for r in range(NROW)
    ]

    col = ITERS * NROW * TILE  # elements of one column's x (and y) stream
    xy_len, w_len = NCOL * col, NCOL * TILE

    def run(length, offset, n):
        """n contiguous elements at offset, of a 1-D tensor of the given length."""
        return TensorAccessPattern(
            (length,), offset=offset, sizes=[1, 1, 1, n], strides=[0, 0, 0, 1]
        )

    def sequence(X, W, Y, *hd):
        xs, ws, ys = hd[:NCOL], hd[NCOL : 2 * NCOL], hd[2 * NCOL :]
        for c in range(NCOL):
            ws[c].fill(W, run(w_len, c * TILE, TILE))
            xs[c].fill(X, run(xy_len, c * col, col))
        for c in range(NCOL):
            ys[c].drain(Y, run(xy_len, c * col, col), wait=True)

    # every column's streams through its own shim tile; left to the placer, streams
    # can cross the whole array
    hd = (
        [f.prod(tile=Tile(c, 0)) for c, f in enumerate(x3)]
        + [f.prod(tile=Tile(c, 0)) for c, f in enumerate(w3)]
        + [f.cons(tile=Tile(c, 0)) for c, f in enumerate(y3)]
    )
    rt = Runtime(
        sequence,
        [np.ndarray[(xy_len,), bf], np.ndarray[(w_len,), bf], np.ndarray[(xy_len,), bf]]
        + hd,
    )
    return Program(iron.get_current_device(), rt, workers=workers).resolve_program()


def build(params, out_dir):
    import aie.iron as iron
    from aie.iron import CompileTime, In, Out

    def design(
        x_in: In,
        w_in: In,
        y_out: Out,
        *,
        ITERS: CompileTime[int],
        TILE: CompileTime[int],
        obj: CompileTime[str],
    ):
        return bcast_mul(ITERS=ITERS, TILE=TILE, obj=obj)

    # long runs are split into more shim BDs than the 16 a shim tile has
    fn = iron.jit(design, aiecc_flags=["--reclaim-runtime-bds"])
    os.makedirs(out_dir, exist_ok=True)
    fmt = params.pop("format", "xclbin")
    if fmt == "elf":
        d = fn.specialize(full_elf=True, **params)
        d.compile(full_elf_path=os.path.join(out_dir, "op.elf"))
        with open(os.path.join(out_dir, "kernel.txt"), "w") as f:
            f.write(d.compilable._full_elf_kernel_name)
        # kept for merging several designs into one ELF (one hardware context)
        with open(os.path.join(out_dir, "design.mlir"), "w") as f:
            f.write(d.as_mlir(None, None, None))
    else:
        fn.specialize(**params).compile(
            xclbin_path=os.path.join(out_dir, "final.xclbin"),
            inst_path=os.path.join(out_dir, "insts.bin"),
        )


if __name__ == "__main__":
    build(json.loads(sys.argv[1]), sys.argv[2])
