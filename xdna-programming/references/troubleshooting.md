# Troubleshooting: symptom → cause → fix

Everything here happened on this box. Grouped by where it shows up.

## Device, driver, environment

| symptom | cause | fix |
|---|---|---|
| no `/dev/accel/accel0`; dmesg `amdxdna ... IOMMU is off, require carveout memory` (ret -19) | booted with `amd_iommu=off` (the GPU-max boot mode) | `npu-toggle` skill: switch to the NPU boot entry and reboot |
| `import pyxrt` fails | not Python 3.13, or `/opt/xilinx/xrt/python` not on the path | use the sandbox venv; `source ~/src/Triton-XDNA/npu-env.sh` |
| env missing in the next tool call (`aiecc`/`pyxrt` not found) | each Bash tool call is a fresh shell | source npu-env.sh in the same command as the work |
| `source: command not found` / bash syntax errors in the user's terminal | the user's login shell is fish | `bash -c 'source ~/src/Triton-XDNA/npu-env.sh; ...'` |
| `air_project/`, `params.txt`, `data.txt` appear in whatever dir a Triton-XDNA script ran from | aircc and the launcher write to the cwd regardless of `AMD_TRITON_NPU_AIR_PROJECT_PATH` | run from (chdir to) a per-process work dir |
| a feature from the Triton-XDNA source is missing (e.g. `resident.set_device_writes`) | the sandbox has a hand-copied snapshot of the backend | `diff -rq` the backend dirs; copy or symlink (`references/triton-route.md` → Changing Triton-XDNA) |
| hand-written build: `no Peano (llvm-aie) install found` / clang++ not found | `PEANO_INSTALL_DIR` unset (npu-env.sh does not set it) | `export PEANO_INSTALL_DIR=~/src/Triton-XDNA/sandbox/lib/python3.13/site-packages/llvm-aie` |
| `LLVM ERROR: Option ... registered more than once` or a nanobind error | mlir-aie and mlir-air bindings in one process | build IRON designs in a subprocess |

## Wrong results

| symptom | cause | fix |
|---|---|---|
| some launches return garbage, and keep doing so from the cache; looks shape-specific (K=512 int8, K=768 bf16) | two processes built in the same AIR project dir — or in the same cwd: aircc always works in `<cwd>/air_project`, and `.build.lock` only guards the configured dir; the mixed binary was cached | per process: its own `AMD_TRITON_NPU_AIR_PROJECT_PATH` **and** `os.chdir` into its own work dir before the first compile (`triton-route.md` → Debugging); delete the bad build |
| 0.3-2% of outputs stale | the NPU does not snoop CPU caches; a post-run sync was skipped | `bo.sync(FROM_DEVICE)` or invalidate (clflushopt) before reading |
| integer outputs wrap instead of saturating | mlir-aie writes AIE2's crSat index on AIE2P | `set_sat()` in the kernel (fix daeb00b on the mlir-aie fork, not in the wheel) |
| ReLU after int8 requant gives wrong values | wheel miscompiles `clamp(x>>s,-128,127).to(i8)` then `max(.,0)` (shift dropped) | `clamp(acc >> s, 0, 255).to(uint8)` (unsigned SRS) |
| int8 Triton GEMM silently wrong | `contract_input_type` cast in the schedule lost the MAC signedness | leave it `None` for integer GEMMs |
| `to_v64uint8` ReLU output wrong sign | 3rd argument is the output signedness | pass 0 for unsigned |
| bf16 results ~2x the expected error, half the values 1 ulp low, a small negative bias | cores start in floor rounding (the sandbox wheel writes crRnd = 0 at core entry) | hand-written kernels: `aie::tile::current().set_rounding(aie::rounding_mode::conv_even)`; Triton kernels: the Peano wrapper rewrite (`triton-route.md` → Numerics), check with `scripts/triton_rounding_check.py` |
| SiLU / GELU / sigmoid / softmax up to ~7% off per element (RMS fine) | `tl.exp` → AIE2P `exp2`, a linear-mantissa approximation (≤ +6.15%) | expected on this backend; judge at the model level (ppl, WER), or write exp yourself on the hand-written route, or keep the op on the CPU |
| epilogue scale reads as 0 | runtime scalars don't reach Triton-XDNA's epilogue herd | constexpr scale |
| 75% of data missing after a memtile split/join | sub-object size ≠ offset stride | `len(offsets) * sub_elems == parent_elems` |
| a model goes from fine to nonsense under int8 (GPT-2 ppl 23 → 68) | per-row activation scales vs activation outliers | `precision="bf16"` (bfp16), or per-channel smoothing |
| a fix "does nothing" | stale cached build (IRON's JIT cache, Triton cache, AIR project); the Triton cache key ignores the Peano root, so a wrapper/compiler change reuses the old binary | wipe the build/cache dir or use a fresh `TRITON_CACHE_DIR`, rebuild, confirm the artifact changed (`PEANO_WRAP_LOG`) |

## Build / compile failures

| message | cause | fix |
|---|---|---|
| aircc fails for a plain elementwise kernel | no transform script (built-in default fails), or f32 data | bf16 data + an example's `transform_aie2p.mlir` |
| `aie.dma_bd` length 16384 words > 16383 | a 64 KB L1 tile | smaller l1 tile or l2_k |
| `aie.buffer ... could not be placed` | L1 (64 KB) full | smaller tiles / depths; move temporaries to the memtile |
| `aie-place-tiles` failure | herd taller than 4 core rows | herd ≤ 8x4 |
| `no ShimNOCTile has ... DMA channel free` | narrow device (`npu2_2col`) or too many streams per column | fewer streams; merge operands; broadcast instead of split |
| memtile channel allocation fails | > 6 MM2S or S2MM on a memtile | count: split 4 + broadcast 1 + out 1 = 6 is the max |
| `Allocator exhausted available BD IDs (maximum 24 available for channel N)` | memtile FIFO depth 3-4 on a 4-way split + 4-way join | depth 2 (double buffering is enough for streaming) |
| `Unsupported register size` / `cannot select G_SELECT` (vector min/max) | Peano legalizer gap | avoid vector smin/smax, or the `~/src/llvm-aie-peano` llc via `PEANO_LLC_REAL` |
| `G_ASHR <N x s32>` fails | Peano has no vector shifts outside SRS | fold into SRS (`to_v64int8(acc, shift, ...)`) |
| `<32 x s32> G_ICMP` (ReLU after srs) | Peano can't legalize | unsigned SRS ReLU |
| core program does not fit | 16 KB program memory | separate builds per role, no unrolling outside matrix loops, `dynamic_objfifo_lowering=True` |
| stack overflow / odd crashes on a core | aiecc's stack measurement fell back to 1 KB | `-fstack-size-section` and `Worker(stack_size=0x1000)` |
| trace build fails "packet flows can deadlock" | 16-32-core herds can't route trace packets (Triton-XDNA trace) | trace 2x2 herds; in IRON leave a column's channels free |
| shim BD count exceeded | long runs split into many BDs | `aiecc --reclaim-runtime-bds`; TaskGroups per phase |
| `aiebu-dump`: "Corrupted transaction binary" on a Triton ELF | tool limitation | experiment instead of disassembling |

## Runtime failures and hangs

| symptom | cause | fix |
|---|---|---|
| run state `ERT_CMD_STATE_TIMEOUT` after another kernel of a merged ELF ran | plain `load_pdi` doesn't undo another device's routes/locks | build the merged ELF with `--expand-load-pdis` |
| a design hangs | FIFO depth too small, missing trailing release, or a full shim task queue deadlocking the command processor | depth ≥ outstanding acquires on both sides; issue drains before long weight tasks |
| a design hangs on a broadcast/forward FIFO while a split FIFO "works"; only core 0 of each column produces output | `TensorAccessPattern` on a **uint8** runtime tensor written in 4-byte words (offset/4, sizes/4): IRON counts tensor elements, so every shim BD moved a quarter of the data (check `len =` in `input_with_addresses.mlir`; it is in elements). A memtile S2MM waiting for the rest hangs; a split only feeds core 0 and a 1/4-size drain "completes" | write the pattern in the tensor's element unit (bytes for uint8); the lowering converts to words. Verified 2026-10-30 (lfm3x decode megakernel) |
| a core computes garbage for every other block of a packed stream, the DMA'd bytes are correct (checksum them in the core) | a vector load from an address not aligned to its size: a 128-byte `load_v<256>(int4)` at 32 mod 64 silently reads the aligned-down address | keep every vector load naturally aligned (e.g. 288-byte Q4 blocks → put the 16 tiles of an object first, scales after); numpy emulators don't model this — test on hardware |
| a megakernel step with several fills per shim channel hangs (one fill per channel works) | all fills queued before the step's drains: a shim channel's task queue is short, the command processor blocks on a full queue whose tasks wait for cores that wait for the not-yet-queued drain | issue a step's tasks interleaved by their position in the step (piece i of n at i/n, inputs before outputs at a tie) |
| NaN / inf only for some `P` (a runtime scalar the core reads from a data block) | the scalar written one slot past a fully used block, into the next block's first bfp16 group (its exponent byte = P's low byte) | give scalars their own bytes inside the block; check every "header" offset against the block size |
| a core function grows past program memory at -O2 or allocates a huge stack frame (vector constants spilled) | Peano spills broadcast vector constants of an always_inline polynomial to the stack and unrolls small nested loops | keep hot helpers NOINL, measure the gain before fighting for 16 KB; `aiecc` checks stack (`stack_size ... insufficient`) |
| a launch suddenly costs +35-80 ms | context evicted (Triton-XDNA keeps 8 by default) and rebuilt | `driver._MAX_LIVE_SESSIONS = 16..24`; one grid per shape |
| contexts exhausted / open fails | FLM holds 10, plus every loaded program of every process | `scripts/npu_status.sh`; free programs; merge designs into one ELF |
| ~1-2.3 ms extra per launch when alternating programs | hw context switch | xclbin only for back-to-back; merge into one full ELF otherwise |
| every launch ~0.2-0.4 ms even for no work | full ELF reloads the PDI (`aiex.configure`) per run | xclbin + persistent context (0.09 ms) when one program runs repeatedly; fuse launches |
| ~100 ms per call | Triton-XDNA with `xclbin` output rebuilds the context each call | keep ELF there |
| kernel launched from a worker thread runs on the wrong backend | Triton's active driver is per thread | `set_active(NPUDriver())` in that thread |
| FLM requests break while testing | two FLM clients on the NPU | don't run `flm run` next to `flm-serve` |

## Performance surprises

| symptom | cause | fix |
|---|---|---|
| Triton GEMM lock stalls ~35% | odd K-step count disables ping-pong | pad K to an even number of steps |
| Triton elementwise kernel ~10x slower than its bytes / 55 GB/s | BLOCK too small: ~2.6-2.9 µs per grid program plus short DMA runs (SwiGLU 2048x3072: BLOCK 1024 18.9 ms, 65536 1.62 ms) | the largest BLOCK whose L1 tiles fit (operands x BLOCK / cores x bytes ≤ 64 KiB) |
| an elementwise op (ReLU, SwiGLU, add) on the NPU loses to the CPU even when perfectly written | ~1 op/byte: DMA-bound at ~76-83 GB/s read+write plus ~75 µs per launch, vs a CPU that keeps 38 MB in its 64 MiB L3 | fuse it into the producing/consuming NPU op, or leave it on the CPU |
| per-core accumulator load/store per K step | Triton-XDNA's GEMM stores the acc to L1 every K step | at the full array it is DMA-bound anyway; for peak, hand-write (cascade, acc in registers) |
| NPU GEMM slower while the CPU streams memory | shared LPDDR5X: NPU GEMM 1.27x slower under CPU streaming | account for it in overlap plans |
| oneDNN 35% slower | a helper thread polluting L3 during GEMMs | don't run memory-heavy helpers next to oneDNN |
| kernel loop not pipelined | stores in the loop, missing `__restrict`, branches on the index, LICM spills | see `handwritten-route.md` → Kernel performance levers |
| transfers slow | strided DDR layout (short runs) | stream-major / tile-contiguous layouts |
| NPU attention slower than the iGPU | 55 GB/s ceiling vs the GPU | keep attention on the GPU/CPU unless KV ≤ 4-bit |

## A hung launch can kill the NPU until reboot (2026-10-30)

| symptom | cause | fix |
|---|---|---|
| dmesg `aie2_tdr_work: Device isn't making progress`, then every launch of every program fails `DRM_IOCTL_AMDXDNA_EXEC_CMD ... err=-5` (ctx connect failed -19) | a design deadlocked (here: a new 32-core megakernel's first launch) and the firmware stopped answering | **reboot**. Tried and failed: `modprobe -r/modprobe amdxdna` (probe then fails `smu cmd 4 failed`, later `D3cold to D0, device inaccessible`), FLR via `/sys/.../reset`, PCI remove + rescan (`not ready after 65535ms`), reset of bridge 00:08.2. Before `modprobe -r`, stop the services that keep `/dev/accel/accel0` open: `systemctl --user stop laya-intent laya comfyui` |

Prevention: bring a new multi-core design up in small pieces (one column, one step, few objects) and grow it; a first launch of a large untested design risks the device.

## Hand-written AIE2P assembly (2026-11-04, ~/src/strata-npu/w4gemm/gen_w8_asm.py)

Peano's scheduler left bfp16 GEMM loops at II 5.5-6 per 4 MACs (accumulator rotation, spills);
hand-scheduled bundles (generator emits `.s`, assembled with `clang --target=aie2p-none-unknown-elf -c`)
reached one MAC per cycle. Timings come from llvm-aie `AIE2PGenSchedule.td` operand cycles
(vmac.f reads ex at +1, acc at +4, writes +6; vldb/vlda x +7; pop.576 +8; lda +7; vmov bm,scd +7).
Things only the hardware taught us:
- **Write ports, not just slots**: vldb.pop.576 uses QEY_WB at +7, vldb x at +6 -> a vldb the cycle
  after a pop writes in the same cycle and the pop's register gets the vldb's data (silent garbage).
  Every LDA-slot load (vlda x, scalar lda incl. `lda el4`) uses QEY_WA at +6. Read the itinerary's
  stage resources (SimpleCycle<QEY_W*_PORT>) and keep one write per port per cycle.
- `lda r, [p], #imm` (post-modify) reads the OLD address; give offsets relative to the incremented ptr.
- pop.576 also loads 512 bits: one `vlda.fill.512` per 8 pops of 72-byte bfp16 blocks.
  FIFOs are tied to p0/lf0/r24 and p1/lf1/r25 (vldb.pop with other pointers does not assemble).
- ZOL (`add.nc lc, rN, #0` = trip count; `movxm ls/le, #label`, le = label of the LAST bundle,
  setup >= 112 bytes before it): loop start and end bundles must be 16-byte aligned or the core
  hangs (launch timeout). `.p2align` pads with nop BUNDLES (extra cycles break exposed timing) ->
  pad every bundle to 128 bits with slot nops (nopa/nopb/nops/nopx/nopm/nopv).
- Program memory is 16 KB per core (ld.lld "will not fit in region 'program'").
- padda imm: multiple of 64 in [-512, 511]; paddxm [sp] multiple of 64.
- Callee-saved: lr, r8-r15, p6, p7. Args: p0, p1, p2 (pointers), r0.. (ints).
- Measured clock ~1.47 GHz (slope of kernel time vs loop trip count) -> bfp16 8x8x8 peak ~48 TOPS.
- Memtile ObjectFifo `repeat_counts` (split([0], ..., repeat_counts=[P])) replays a memtile object
  to the cores; P = 48 works, P = 64 timed out.
- One shim/memtile channel for all Y of a 32-core GEMM capped it (~14 GB/s); splitting the join
  over two memtiles/shims took data movement from 12.2 to 8.2 ms.
Debug pattern that found all of the above: mix asm and C kernels per role (head/mid/tail) and feed
structured data (A = 1, W depending on column / one k block only) so the wrong output tells which
register, block or k step broke.
