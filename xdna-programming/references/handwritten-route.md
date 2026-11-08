# Hand-written route: IRON designs + Peano kernels

## Contents
- When it pays, and how a model gets translated
- Anatomy of an op (and the tested skeleton)
- Per-core kernels (Peano)
- Kernel performance levers (measured)
- IRON designs (mlir-aie 1.4 API)
- Design patterns that worked
- Building
- Running with pyxrt; one context for many designs
- Packaging as `tl.extra.npu.<op>`
- Verifying a hand-written op
- Hardware trace
- Deeper references

## When it pays, and how a model gets translated

| | Triton route | hand-written |
|---|---|---|
| 3x3 int8 conv, Ci=Co=256 | GEMM-style ~7 TOPS | **52.6 TOPS, 86% of peak** (cascade chains, weights stationary) |
| OmniVoice backbone step | 113 launches, 2-3x *slower* than CPU int8 | **1 launch, 1.65-1.74x faster** than CPU int8 |
| effort | hours | conv3x3 ~1 day; qwen3_stack several days (~800 lines C++, ~640 IRON, ~630 host) |

There is no automatic PyTorch → mlir-aie conversion. The OmniVoice stack was translated by
hand, and the same steps apply to any block:

1. Read the model code and config: shapes, eps, RoPE, mask semantics, what feeds what.
2. Write a mapping table: each PyTorch op → where it runs (a GEMM cascade chain, an epilogue
   fused into the last MAC, a post-pass on all cores, attention on a column, host).
3. Fix the data layout: everything moves as fixed tiles (qwen3_stack: 32 rows x 128 columns
   of bfp16 = 4608 bytes), DDR stream-major so each transfer is one run.
4. Budget the time: weights / 55 GB/s, MACs / (32 x 512 x f), launches, phase round trips
   (~10 µs each). If the budget does not beat the CPU, stop here.
5. Per-core kernels, single core first, bit-exact against a CPU model with the same rounding.
6. The IRON design: FIFOs, workers, cascade flows, the runtime sequence phase by phase.
7. Host: weight packing (cached by content hash), builds per variant, launch.
8. Verify layer by layer against PyTorch (hooks), then end to end (logits, task metric).
9. Integrate: a custom op + pattern match in torch.compile (`references/integration.md`).

Only the weights come from PyTorch; torch.compile only finds the block and substitutes the op.

## Anatomy of an op (and the tested skeleton)

| file | role |
|---|---|
| `<op>_kernel.cc` (Triton-XDNA: `kernels/<op>_core.cc`) | per-core `extern "C"` functions, compiled by Peano |
| `<op>_design.py` (`kernels/<op>_design.py`) | IRON: FIFOs, workers, cascade flows, runtime sequence; **run as a subprocess script** → xclbin + insts.bin, or a full ELF |
| `<op>.py` (`language/npu/<op>.py`) | host: compile the kernel (cache), build the design (subprocess, cache), pack weights, pyxrt context and BOs, run, unpack |

`assets/handwritten_op/` is exactly that, for `y = x * w` on all 32 cores (x split per core
through each memtile, w broadcast per column, outputs joined), xclbin or ELF:

```bash
source ~/src/Triton-XDNA/npu-env.sh
python ~/.claude/skills/xdna-programming/assets/handwritten_op/bcast_mul.py              # xclbin
python ~/.claude/skills/xdna-programming/assets/handwritten_op/bcast_mul.py --format elf --iters 64
```

Measured 2026-10-28: builds in ~1 s; PASS, 100% equal to torch's bf16 rounding; 1M bf16
values 0.14 ms per launch (~30 GB/s), 4M values 0.30 ms (57 GB/s = the DDR ceiling). The
CPU does this in 0.02-0.06 ms (cache-resident) — an elementwise op is the wrong thing to put
on the NPU; the skeleton exists for the plumbing. Copy the directory, rename, then replace the
kernel and the design. Cache: `~/.cache/xdna_skeleton/` (`XDNA_SKELETON_CACHE`).

## Per-core kernels (Peano)

```bash
$PEANO_INSTALL_DIR/bin/clang++ -O2 -std=c++20 --target=aie2p-none-unknown-elf -DNDEBUG \
  -Wno-deprecated-declarations -I$SITE/mlir_aie/include -fstack-size-section \
  -D__AIE_API_AIE_ADF_HPP__ -DMY_DEFINE=... -c kernel.cc -o kernel.o
```

`SITE` = `~/src/Triton-XDNA/sandbox/lib/python3.13/site-packages`. `-fstack-size-section` lets
aiecc size each core's stack from the call graph; `-D__AIE_API_AIE_ADF_HPP__` skips the ADF
graph headers. Geometry goes in `-D` defines (one object per geometry, cached by source +
defines + toolchain versions).

Building blocks that work in this Peano (from `conv3x3_cascade.cc`, `qwen3_stack_core.cc`):

| need | code |
|---|---|
| int8 8x8x8 MAC | `v64acc32 c = mul_8x8_8x8(v64int8 a, v64int8 b); c = mac_8x8_8x8(a, b, c);` |
| bfp16 MAC (bf16 data) | `using BV = aie::block_vector<bfp16ebs8, 64>; using ACC = aie::accum<accfloat, 64>;` read with `aie::block_vector_input_buffer_stream<bfp16ebs8, 64> s(ptr); s >> x0 >> x1;` then `ACC(::mac_8x8_8x8T(x, y, acc))`, `ACC(::mul_8x8_8x8T(x, y))`; write with `aie::block_vector_output_buffer_stream` |
| cascade out | int32: `put_mcd(extract_v16acc32(c, i), 1)` for i = 0..3; fp32: `v64accfloat v = acc; put_mcd(::extract_v16accfloat(v, i));` for i = 0..3 |
| cascade in | `get_scd_v64acc32()`, `ACC(::get_scd_v64accfloat(1))`, `get_scd_v16accfloat(1)` |
| int8 requant | `to_v64int8(acc, shift, 1)`; ReLU = `to_v64uint8(acc, shift, 0)` (3rd arg = **output** signedness); call `set_sat(); set_rnd(9);` first (round half up, verified bit-exact) |
| sliding window | aligned loads + `shift_bytes(v0, v1, 8 * k)` (VSHIFT issues beside the VMACs) |
| bf16 math | `aie::load_v<32>`, `aie::mul` → `aie::accum<accfloat, 32>` → `.to_vector<bfloat16>()`, `aie::mac`, `aie::msc`, `aie::max`, `aie::broadcast`, `aie::select`, `aie::transpose`, `aie::interleave_zip` |
| rounding | `aie::tile::current().set_rounding(aie::rounding_mode::conv_even)` — cores start in floor |
| row sums cheaply | multiply a block by a bfp16 block of ones on the matrix unit: each row's sum in all 8 lanes |
| exp | exp2 of bf16 products with log2(e) folded into the scale (qwen3_stack softmax); AIE2P `exp2` is a linear-mantissa approximation (≤ +6.15%): where that matters, correct the mantissa with a polynomial yourself |

## Kernel performance levers (measured)

- **2x2 register blocking, 4 independent accumulators**: sustains 1 VMAC/cycle (latency 6, bypass
  at 4). Five accumulator registers exist; a sixth accumulator spills.
- **Software pipelining**: `#pragma clang loop pipeline_initiation_interval(4)` — Peano pipelines
  a loop only if it has **no stores** (qwen3 GEMM inner loop: 5 bundles per 4 MACs, 7 without).
  Peano ignores `chess_prepare_for_pipelining`; `min_iteration_count(N)` helps; check with
  `-Rpass=pipeliner`. Only the innermost single-block loop pipelines; keep its body one
  straight-line region (`-aie-postpipeliner-maxii` defaults to 60).
- **`__restrict` on every pointer**, and copy loops need restrict + unroll to overlap.
- **LICM spills**: the next channel pair's weight loads hoisted out of the loop overflowed the
  registers (8 KB spills) → one flat loop over (block, pair), pointer advanced by the induction
  variable.
- `[[gnu::always_inline]]` after a lambda's parameter list is silently ignored (17.8K bundles);
  use `__attribute__((always_inline))`.
- **No scalar float** in hot code (soft-float); `x * (1/K)` and `/128` folded into exact bf16
  products or into gamma. Signed power-of-2 divide → `__divsi3`: use unsigned shifts.
- **Aligned loads + VSHIFT** instead of unaligned loads: loop density 57% → 95%.
- **Program memory is 16 KB per core**: build the source twice for different roles (`-DSTACK_TAIL`
  in qwen3_stack: tails vs others), no unrolling outside matrix loops, `noinline` rare paths,
  drive many phases with one loop body reading counts from a control buffer.
- **Stack**: if aiecc's measurement falls back (1 KB), set `Worker(stack_size=0x1000)` by hand.
- Measure **static loop density** = VMAC bundles / loop bundles (ours: single core 94.7-95.4%;
  cascade head 91.1, mid 87.5, tail 90.6%; mlir-aie's `mm` 2x2: 49-79.5%), then the trace.
  `~/src/mlir-aie-latest/skills/aie-kernel-opt/SKILL.md` covers the remarks report in depth.

## IRON designs (mlir-aie 1.4 API)

The sandbox has mlir_aie 1.4.5.dev51: `Runtime(seq_fn, fn_args)`, `fill`/`drain` on FIFO
handles, `Worker(tile=...)`. Ignore 1.3-era code (`rt.sequence()`, `SequentialPlacer`,
`Worker(placement=...)`).

```python
from aie.iron import Buffer, CascadeFlow, Kernel, ObjectFifo, Program, Runtime, Worker
from aie.iron.controlflow import range_          # range_ in core bodies, not range
from aie.iron.device import Tile
from aie.iron.runtime import TaskGroup
from aie.helpers.taplib import TensorAccessPattern

k   = Kernel("fn_name", "/abs/path/kernel.o", [tile_ty, tile_ty, np.int32])
a3  = ObjectFifo(quad_ty, depth=1, name="a3_0")                        # DDR -> memtile
a1  = a3.cons().split([r * TILE for r in range(4)], obj_types=[tile_ty] * 4,
                      names=[...], depths=[2] * 4, tile=Tile(c, 1))   # memtile -> 4 cores
b1  = b3.cons().forward(obj_type=tile_ty, depth=2, name="b1_0", tile=Tile(c, 1))  # broadcast
o1  = o3.prod().join([r * TILE for r in range(4)], ...)               # 4 cores -> memtile
st  = Buffer(st_ty, name="st_0_0")                                     # per-core persistent L1 state
w   = Worker(body, [a1[r].cons(), b1.cons(), o1[r].prod(), st, k], tile=Tile(c, 2 + r),
             stack_size=0x1000, dynamic_objfifo_lowering=True)        # keep loops, not unrolled
CascadeFlow(w_west, w_east)                                            # accumulators west -> east
hd  = [a3.prod(tile=Tile(c, 0)), ...]                                  # pin shim per column
rt  = Runtime(sequence, [np.ndarray[(n,), dt], ...] + hd)
prog = Program(iron.get_current_device(), rt, workers=workers).resolve_program()
```

In the runtime sequence: `h.fill(tensor, tap, group=tg)`, `h.drain(tensor, tap, wait=True,
group=tg)`, `tg = TaskGroup(); ...; tg.finish()` per phase so BDs are freed. A tap is
`TensorAccessPattern((len,), offset=o, sizes=[d0, d1, d2, d3], strides=[...])` in elements:
shim limits apply (innermost wrap ≤ 1023 words when dims are used, outer repeat ≤ 63, 16 BDs
→ `--reclaim-runtime-bds`). Contiguous runs as `sizes=[1, 1, 1, n]` are fine.

Upstream pitfalls worth rereading (`aie-code-creator/references/pitfalls.md`): trailing
`release` after sliding-window loops (deadlock), FIFO depth ≥ producer + consumer
outstanding, `split`/`join` sub-object size must equal the offset stride (75% of data
silently vanishes otherwise), `wait=True` on the final drain. Memtile FIFOs on a 4-way
split + 4-way join: depth 2 — depth 3-4 runs out of the memtile's 24 BD IDs per channel
(`Allocator exhausted available BD IDs`), and deeper buys nothing for streaming.

## Design patterns that worked

1. **GEMM as a cascade chain over K** (qwen3_stack): a row of 8 cores; core c holds K-slice c of
   its 32 activation rows (loaded once per GEMM, `abuf`); weights stream per column from DDR
   through memtile c, broadcast to its 4 cores; the tail (column 7) finishes each 32-column
   group in the registers of its last MAC and applies the epilogue (RMSNorm: the chain passes
   sums of squares first; residual add; final norm + logits), writing bfp16 straight into the
   output object; per-column outputs joined in the memtile.
2. **Weights stationary** (conv3x3): each core keeps its weights for the whole image; memtiles
   broadcast input lines to the same chain position in all columns; 2- or 4-core vertical
   chains split Ci; the tail requantizes (SRS, ReLU = unsigned saturation). Every input pixel is
   used 9x and the 9·Ci reduction never leaves the accumulators.
3. **One static schedule for every core**: phases (QKV, post-pass, attention, O, gate/up, down,
   head) driven by counts a `phase` kernel writes into a control buffer, so one loop body
   serves all of them (program memory).
4. **Fuse at the boundaries**: `silu(gate) * up` computed by the down GEMM's cores while they
   load their A slices; q/k-norm + RoPE + V→V^T as a post-pass on all 32 cores (the tails were
   the bottleneck); attention per column (column c = kv head c; 4 cores = 2 q heads x 2 query
   blocks; K and V^T arrive on the weights' broadcast path; online softmax over 64-key chunks,
   o and l rescaled by the same bf16 factor so its rounding cancels).
5. **Variable lengths by builds**: rows in groups (64 positions per sequence per group); one
   build per group count (1-6), picked per call; padded keys masked; two sequences per launch.
6. **Pairing passes** to reuse each streamed weight object twice saved ~25% (not 50%: the paired
   passes become MAC-bound at ~1.6k cycles per object vs ~1.1k streamed).

History of the OmniVoice step (28 layers, NG=1): 24.0 ms first one-launch version → 17.7
(attention on all 8 columns) → 15.75 (silu·up fused) → 14.78 (no soft-float) → 13.66
(pipelined MAC loop) → 13.35 (epilogues in MAC registers) → 12.73 (post-pass on all cores) →
12.5. Weight-stream floor ~9 ms. Write-up: `~/src/torch-xdna/results/omnivoice_npu.md`.

## Building

- **Always a subprocess**: mlir-aie's MLIR bindings and mlir-air's (loaded by Triton-XDNA)
  cannot share an interpreter ("Option registered more than once", or a nanobind error with
  DEEPBIND). `subprocess.run([sys.executable, design.py, json.dumps(params), tmpdir],
  env=dict(os.environ, PEANO_INSTALL_DIR=...))`.
- `fn = iron.jit(design, aiecc_flags=["--reclaim-runtime-bds"])`, then
  `fn.specialize(**params).compile(xclbin_path=..., inst_path=...)`, or
  `d = fn.specialize(full_elf=True, **params); d.compile(full_elf_path=...)` with the kernel name
  in `d.compilable._full_elf_kernel_name`; save `d.as_mlir(None, None, None)` if the design may
  be merged later (IRON's own cache can hand back a build without its `aie.mlir`).
- Cache by sha256(source, params, toolchain versions); build into `<dir>.<pid>.tmp` then
  `os.replace` (atomic); a thread lock around builds. After a failed build, IRON may reuse a
  stale `.o`/xclbin: wipe the project dir.

## Running with pyxrt; one context for many designs

`assets/handwritten_op/bcast_mul.py` has both loaders (`XclbinProgram`, `ElfProgram`):

- xclbin: `register_xclbin`, `hw_context(dev, uuid)`, `kernel(ctx, name)`, instructions in a
  `cacheable` BO on `group_id(1)`, data BOs `host_only` on `group_id(3 + arg)`, run
  `kernel(3, insts_bo, n_bytes, *bos).wait()`.
- full ELF: `pyxrt.elf(path)`, `hw_context(dev, elf)`, `pyxrt.ext.kernel(ctx, name)`, BOs
  `host_only` group 0, `run = pyxrt.run(kernel); run.set_arg(i, bo); run.start(); run.wait()`.
- Fill via `np.frombuffer(bo.map(), ...)`; `bo.sync(XCL_BO_SYNC_BO_TO_DEVICE)` before the run,
  `FROM_DEVICE` after — the NPU is not coherent. Weights: write and sync once.
- Keep program objects alive (the context lives with them); allocate BOs once.
- Which format: one program called back to back → xclbin (~0.09 ms + work). Several programs
  alternating (a model's layers) → **merge them into one full ELF**: rename each `aie.device`
  (`sym_name`), point its runtime sequence's `aiex.npu.load_pdi` at it (`device_ref`),
  concatenate, `aiecc --unified --peano=$PEANO_INSTALL_DIR --get-full-elf
  --full-elf-name=model.elf --reclaim-runtime-bds --expand-load-pdis model.mlir`; kernels are
  `<device>:sequence`. ~0.4 ms reconfiguration per launch instead of a ~2.3 ms context switch.
  Without `--expand-load-pdis` the next run of another kernel TIMED OUT;
  `--load-pdi-to-ctrl-pkt` needs shim DMA channels the design already uses. Code:
  `conv3x3_design.py: merge()`, `conv3x3.py: share_context()`.
- Per-call scalars without a rebuild: put them in a trailer of a data buffer (conv3x3's int32
  shift after each core's weights; `set_shift` rewrites it and syncs).
- Host layout work (packing to tiles) can dominate: conv3x3 uses an OpenMP C helper built with
  the system compiler on first use (pack 0.8 ms vs torch permute 3 ms for 25 MB).

## Packaging as `tl.extra.npu.<op>`

- `amd_triton_npu/language/npu/<op>.py` + `kernels/<op>_core.cc` + `kernels/<op>_design.py`;
  export it in `language/npu/__init__.py`; reuse conv3x3's helpers (`_peano`, `_toolchain`,
  `_key`, `_device`); cache in `~/.cache/amd_triton_npu/<op>` (env override).
- An example `examples/<op>/<op>.py`: random weights (with outlier channels), every build
  variant, an isolation check, exit 0/1; register it in `examples/generate_readme.py`.
- Copy `language/npu/` into the sandbox (`.../triton/language/extra/npu/`) by hand.
- Why a language op and not `@triton.jit`: weights resident across a call and partial sums
  passed core to core have no tile semantics (precedent: `tl.extra.cuda.libdevice`).

## Verifying a hand-written op

- **Integers**: bit-exact against the CPU (conv3x3: an fp32 conv of integer tensors is exact
  below 2^24).
- **bfp16**: a CPU model with the same rounding points (`qwen3_stack.py: bfp_encode` models the
  cores' conversion) gives ~1.5% per GEMM stage; attention adds 2-3% on flat attention; random
  2-layer stack ~5% vs fp32 (tolerance 8%); trained OmniVoice 1.3-2.3%. A wrong layout, mask
  or rotation costs far more than that, which is what the tolerance catches.
- **Isolation**: change sequence 0; sequence 1's output must stay identical bit for bit.
- **Every build variant and edge** (group counts 1-6, 1 and 384 positions, uneven pairs, every
  partition / padding split).
- **Intermediates** per layer vs a reference with the same rounding (`npu_kernels/omni/test_step.py`),
  but judge by the final output too — intermediate comparisons had artifacts of their own.
- **In production**: check the first call of each build against the original PyTorch graph
  and fall back on mismatch (`torch_xdna/stack.py`).

## Hardware trace

```python
from aie.dialects.aie import CoreEventAIE2P as E
prog.enable_trace(trace_size=1 << 20, workers=[w5, w7], egress_shim_col=6,
                  coretile_events=[E.INSTR_CALL, E.INSTR_RETURN, E.LOCK_STALL, E.CASCADE_STALL,
                                   E.STREAM_STALL, E.MEMORY_STALL, E.INSTR_VECTOR, E.ACTIVE])
```

The trace buffer becomes the runtime sequence's last argument; the trace packets need a free
shim column and channels (qwen3_stack's traced build drops column 6's attention). Parse with
`python -m aie.utils.trace.parse` (needs `input_with_addresses.mlir`). Read: VMAC share of
ACTIVE, lock stalls (waiting for DMA), cascade stalls (backpressure from a slower neighbour),
memory stalls (bank conflicts). conv3x3: 87.5% of the run in VMAC, 90.2% in steady state.

## Deeper references

- Upstream agent skills (local): `~/src/mlir-aie-latest/skills/aie-code-creator/` (references:
  `python_api.md`, `patterns.md`, `kernel_intrinsics.md`, `architecture.md`, `pitfalls.md`,
  `builtin_kernels.md` — `aie.iron.kernels` / `aie.iron.algorithms` may already have your
  op), `aie-kernel-opt/` (Peano levers and traps), `aie-dataflow-opt/`, `aie-hw-bringup/`.
- `~/src/mlir-aie-latest/programming_examples/` (`basic/`, `ml/`: conv2d, resnet, llama_3_2_1b,
  mobilenet, yolo26n, softmax, rope, swiglu, block_datatypes) and `aie_kernels/`.
- Ours: `~/src/Triton-XDNA/amd_triton_npu/language/npu/kernels/` (conv3x3_*, qwen3_stack_*),
  `~/src/torch-xdna/npu_kernels/` (research copies), `~/npu-fa` (FA decode + GDN, C++ XRT host),
  write-ups `~/src/torch-xdna/results/conv3x3_cascade.md`, `omnivoice_npu.md`.
