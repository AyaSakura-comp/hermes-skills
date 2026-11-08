# XDNA2 on this box: hardware facts and measured costs

Device: "NPU Strix Halo", aie2p (npu2), `xrt-smi examine` topology 6x8; XRT 2.23.0,
amdxdna 2.23, NPU firmware 1.1.2.65. Labels: **[spec]** = mlir-aie target model / AMD
docs, **[meas]** = measured here (date, conditions), **[inf]** = inferred.

## Contents
- Array and memories
- Compute: MACs, registers, formats
- Data movement limits
- Rooflines (NPU vs CPU)
- Fixed costs per launch / context
- Hardware contexts and partitions
- Best results so far (what is reachable)

## Array and memories

| | |
|---|---|
| layout | 8 columns x 6 rows: row 0 shim tiles (DDR <-> array), row 1 memtiles, rows 2-5 compute cores = 32 cores **[spec]** |
| core data memory (L1) | 64 KiB per core; neighbours' memories are reachable too **[spec]** |
| core program memory | **16 KiB per core** — big kernels (many unrolled functions) do not fit; the qwen3_stack tails needed `dynamic_objfifo_lowering=True` and no unrolling outside the matrix loops **[spec, meas]** |
| memtile (L2) | 512 KiB per column **[spec]** |
| clock | 61.0 TOPS int8 theoretical = 32 cores x 512 MAC x 1.86 GHz **[inf from conv3x3 timing]**; one OmniVoice trace ran at ~1.66 GHz **[meas]** |
| host memory | LPDDR5X shared with CPU and iGPU; the NPU is **not cache coherent** with the CPU **[meas: 0.3-2% stale results without post-sync]** |

## Compute: MACs, registers, formats

- **int8**: `mac_8x8_8x8` = 8x8 x 8x8 = 512 MACs per VMAC instruction; one VMAC per cycle
  per core at best. VMAC latency 6 cycles, but the accumulator input is read at cycle 4 with a
  bypass: **4 independent accumulators sustain 1 VMAC/cycle** **[meas, conv3x3]**.
- **bf16 matmul runs as bfp16** (`bfp16ebs8`: 8 values share one 8-bit exponent, 8-bit
  signed mantissas; 9 bytes per 8 values; `mac_8x8_8x8T`, fp32 accumulators). Error ~0.94%
  relative per GEMM, independent of K; an outlier only costs its 7 block neighbours **[meas]**.
  Native bf16 `mmul` (4x8x8) is emulated: ~10 MAC/cycle **[meas, npu-fa]**.
- **int4 is a storage format, not a faster MAC**: Peano's `mul_4x16_16x16(v64int8, v256int4)`
  unpacks the nibbles to int8 and issues two int8 matrix ops, so the peak stays the int8 rate;
  mlir-air's Q4 decode kernel (`fused_decode/kernels/q4_k.h`) turns nibbles into float → bf16 on
  the core and does bf16 math. `aie::to_float(vector<int4>)` (signed) folds to zero on Peano: load
  `uint4` and sign-correct with `(u ^ 8) - 8` on the packed bytes. 4-bit only pays where the
  weight stream is the limit (decode GEMV: half of int8's bytes) **[spec, source]**.
- **No fp32 vector multiply** (emulated with 9 bf16 partial products — GDN in fp32 was 8x slower
  than with a bf16 state) and **no vector int32→float conversion** (VCONV does fp32↔bf16/bfp16
  only): an int8 GEMM with a bf16 epilogue was 8x slower **[meas]**.
- **No scalar FPU**: scalar float `*` or `/` in a kernel becomes soft-float calls. Fold constants
  into exact bf16 products, precompute reciprocals on the host **[meas]**.
- **Accumulator registers**: five 2048-bit registers (dm0-dm4) → at most 2x2 register blocking
  (4 accumulators of 8x8 int32 or 64 fp32); a 6th accumulator spills **[meas]**.
- **Rounding**: with the sandbox's mlir-aie wheel a core starts in floor mode (its core entry
  writes crRnd = AIE2P control register 1 = 0). fp32→bf16 via `acc.to_vector<bfloat16>()`
  matched torch's round-to-nearest-even for 51.5% of values (rel err 3.25e-3); after
  `aie::tile::current().set_rounding(aie::rounding_mode::conv_even)` 100% (1.66e-3)
  **[meas 2026-10-28, assets/handwritten_op]**. Triton kernels floor too (bf16 multiply 51.4%
  equal, bias −2.7e-3) until the core entry is rewritten to 12 = conv_even through a Peano
  wrapper (100%) **[meas 2026-10-29, scripts/triton_rounding_check.py]**. Newer mlir-aie
  source writes 12 for float cores and 9 (positive_inf) for integer SRS
  (`AIECoreToStandard.cpp`) **[spec, source]** — re-check after a wheel upgrade. Whether
  qwen3_stack's fp32→bfp16 conversions floor too is unchecked — a likely part of its ~1.5%
  per GEMM stage.
- **exp**: `exp2` (what `tl.exp` / `tl.sigmoid` lower to) floors its input to bf16 and uses a
  linear-mantissa `2^n·(1+f)`: up to +6.15% error; SwiGLU's worst element 7.4% off
  **[meas 2026-10-28, bit-level CPU model matched 96.75% of outputs exactly]**.
- **Saturation**: on AIE2P crSat is control register 0; mlir-aie's core entry writes AIE2's
  index 9 (crPackSize on AIE2P), so integer SRS never saturates unless the kernel calls
  `set_sat()` **[meas; fix in ~/src/mlir-aie-latest daeb00b, not in the wheel]**.
- **Cascade**: 512 bits per `put_mcd` / `get_scd_*` beat between adjacent cores; both
  horizontal (qwen3_stack: a row of 8 cores, west to east) and vertical chains (conv3x3: 2- or
  4-core chains down a column) work on AIE2P **[meas]**. A 64-lane fp32 accumulator =
  4 beats; handing 4 accumulators over costs ~16 beats, hidden behind the block hand-over.

## Data movement limits

| limit | value | consequence |
|---|---|---|
| memtile DMA channels | 6 MM2S + 6 S2MM | split into 4 cores (4) + broadcast (1) + output (1) = 6: a column's GEMM design is at the limit **[meas]** |
| memtile BD IDs | 24 per channel | a 4-way split + 4-way join with FIFO depth 3 or 4 fails: `Allocator exhausted available BD IDs (maximum 24 available for channel 1)`; depth 2 builds **[meas 2026-10-28, two independent designs]** |
| shim tile DMA channels | 2 MM2S + 2 S2MM per column | narrow (2-column) designs cannot feed 6 streams **[meas]** |
| core DMA channels | 2 in + 2 out | |
| broadcast | one memtile channel feeds several cores | weights to a column's 4 cores cost 1 channel |
| shim buffer descriptors | 16 per shim tile | long runs are split into several BDs: `aiecc --reclaim-runtime-bds` |
| BD shape (shim) | 3 tile-level dims + innermost run; innermost wrap ≤ 1023 words; outer repeat ≤ 63 | decides DDR layouts; QKV pairing in qwen3_stack needed a 4th dim and was dropped |
| L1 BD length | ≤ 16383 words | a 64 KB L1 tile (e.g. l2_k=256 x l1_n=256 int8) is rejected |
| herd height | ≤ 4 core rows | |
| DDR → array | **~55 GB/s ceiling array-wide**; 12.6 GB/s per stream, linear to 4 streams, flat at 8-16 **[meas, bw.py 2026-09-25]**; turbo pmode +5% only; HOST_ONLY vs CACHEABLE BOs the same. **Cause [meas 2026-10-31]: ~31 B per NPU H-clock cycle** (cap scales with DPM: 24.6 GB/s @ hclk 792, 39.2 @ 1267, 54.8 @ 1800 = 95% of 32 B × 1.8 GHz); DPM 7 is already max, so no headroom. NOT the IOMMU (userptr 4K vs PMD-mapped THP identical) and NOT DRAM/FCLK | lower pmodes cut DDR BW proportionally (powersaver = −55%) |
| DDR ↔ array, read + write concurrent | **39 GB/s read + 39 GB/s write at once** (bcast_mul asset, ITERS=512, 134 MB/launch, 1.71 ms) — the ~55 GB/s ceiling is per direction. Power: this DMA-only load costs **+12 W** at the socket; xrt-smi gemm (51 TOPS, no DDR) +7.5 W; the w8 GEMM (37 TOPS + 36 GB/s) +27 W — the excess is on-chip data movement, not the DDR path **[meas 2026-11-05]** | — |
| DDR → array → DDR (read + write) | streaming the same bytes in and out on 32 cores: t ≈ **71-79 µs + bytes moved / 76-83 GB/s** (read + write combined, ~38-42 GB/s each way); 8 MiB int8 in + 8 MiB out = 0.29 ms per launch; 2 shim streams per column instead of 1: no faster; a DMA-only version (no core) 0.276 ms **[meas 2026-10-28, int8 ReLU, two independent builds]** | an elementwise op is DMA-bound: the cores computed ~3-8 µs of the 0.29 ms |
| stream-major layouts | one contiguous run per transfer: 1024-row conv 2.72 → 1.65 ms vs 320-byte strided runs **[meas]** | |
| command processor | a full shim task queue stalls it; with long weight tasks queued it can deadlock → issue drains before long weight tasks **[meas]** | |

## Rooflines (NPU vs CPU)

| | NPU | CPU (Zen 5, 16 threads best, 32 slower) |
|---|---|---|
| int8 | 51.0 TOPS `xrt-smi validate -r gemm` (61 theoretical) | 9.66 TOPS `torch._int_mm` |
| bf16 | bfp16 at the int8 rate in a hand kernel; Triton GEMM ~6.9 TFLOPS | 4.43 TFLOPS |
| fp32 | no vector fp32 multiply | 1.63 TFLOPS |
| memory | ~55 GB/s (weight streaming in practice 33-40 GB/s) | ~118 GB/s read (oneDNN streams weights at 100-114) |
| ridge | ~930 ops/byte | ~82 ops/byte |

The NPU's roof beats the CPU's only above ~176 int8 ops/byte. A DDR-fed Triton int8 GEMM
reaches 6-7 TOPS on Qwen3-0.6B shapes and up to 9.9 TOPS on Gemma 4 E2B's gate_up/down at
M=1024 (measured 2026-10-28: qkv 7.45, gate_up 9.76, down 9.86, qwen3 o 5.54 TOPS).

## Fixed costs per launch / context [meas]

| what | cost |
|---|---|
| XRT no-op dispatch | ~50 µs |
| xclbin + insts.bin, persistent context, back to back | ~0.09 ms + work (a streaming design's fitted intercept: 71-79 µs) |
| queuing the next launch before waiting on the last | hides ~50 µs of host round trip: 8 MiB ReLU 286 → 232-247 µs per launch (intercept ~27 µs); 4 queued no better than 2 |
| creating a hw context + loading an xclbin | 53-67 ms; the first launch on it 2.9-3.2 ms (loads 32 core programs) |
| full ELF (Triton-XDNA's default on npu2): `aiex.configure` reloads the PDI every run | 0.21 / 0.22 / 0.28 / 0.39 ms for 4 / 8 / 16 / 32 cores (Triton GEMMs); 0.14 ms for the 32-core skeleton op |
| switching between two hw contexts | ~1.1 ms (two Triton GEMM xclbins), ~2.3 ms (two IRON designs) |
| designs merged into one full ELF (`--expand-load-pdis`) | ~0.3-0.5 ms reconfiguration per launch, no switch |
| reopening an evicted context | ~35 ms (vLLM), 50-80 ms (OmniVoice GEMMs) |
| Triton-XDNA with `xclbin` output format | context rebuilt per call, ~100 ms — keep ELF there |
| XRT BO sync (clflush on the launching thread) | 1.5-2.5 ms per 48 MiB under load |
| mapping a shared (HSA) buffer | ~11 ms, pooled after first use |
| plain Triton-XDNA launch without resident tensors | every arg memcpy'd in (output too) and synced; ~0.3 ms Python |
| Triton int8 GEMM block | ~34 µs fixed per 512² block not overlapped |

## Hardware contexts and partitions [meas]

- Each loaded program (xclbin or ELF; in Triton-XDNA each compiled kernel = each grid/shape) holds
  one hw context. The device ran out around ~32 in practice; the system FLM server
  (`flm serve gemma4-it:e4b`, :52625) holds **10**. See who holds what:
  `xrt-smi examine -r aie-partitions` (PIDs) or `scripts/npu_status.sh`.
- amdxdna 2.23 puts every context into one 8-column partition: narrow `npu2_Ncol` builds still
  time-share (no spatial sharing), even with FLM stopped.
- Same tiling + K ⇒ byte-identical PDI across M/N; only insts.bin differs (one context could run
  every shape) — but per-launch cost and int32 traffic still lost to the CPU at M=128.

## Best results so far (what is reachable)

| work | result |
|---|---|
| 3x3 int8 conv, Ci=Co=256, 1536x64, hand-written cascade design | 2.205 ms = **52.6 TOPS (86% of 61)**, 90.2% VMAC per core, bit-exact |
| OmniVoice backbone step (28 Qwen3 layers + heads, cond+uncond), one launch | 12.5 / 21.7 / 55 ms at 58 / 113 / 264 positions; generate() 1.65-1.74x CPU int8 |
| VGG-16 batch 1, all conv+linear MACs on NPU | 20.0 ms vs Inductor fp32 32.2 ms; batch 8: 68.5 vs 142-162 |
| Triton int8 K-loop GEMM, 512² block | 6.2-9.9 TOPS |
| mlir-aie whole_array GEMM 4096³ (hand-tuned upstream) | 6.9-7.75 TOPS |
| flash-attention decode, 20k ctx (hand-written, bfp16 KV) | 497 µs vs GPU 134 µs — NPU attention does not beat the iGPU |
| Gemma 4 E2B prefill GEMMs via NPU in vLLM | prefill 3.6K 1883 → 1626 ms (−14%); decode unchanged |
