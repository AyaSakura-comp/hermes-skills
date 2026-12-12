# Strix Halo XDNA2 (`AIE2P` 8×4) Silicon-Calibrated Hardware Ceilings & Known Traps

All numbers empirically calibrated on local Strix Halo (`0000:c3:00.1`, Ryzen AI MAX+ 395, 8 cols × 4 compute rows = 32 AIE2P cores, 8 MemTiles, 8 ShimTiles).

## 1. Silicon-Calibrated Physical Ceilings (`spec_db.py`)

| Subsystem | Metric | Calibrated Value | Notes |
|---|---|---:|---|
| **Compute Array** | Sustained DPM7 Clock | **`1.80–1.81 GHz`** | Drops to `900–1,400 MHz` if GPU/CPU consumes > `110 W` shared PPT |
| **BFP16 Peak MAC** | `mac_8x8_8x8T` (32 cores) | **`59.31 TFLOPS`** | `512 MACs = 1,024 FLOPs / cyc / core × 32 × 1.81 GHz` |
| **Host DDR ↔ Shim** | Sustained Aggregate Read | **`55.3–56.4 GB/s`** | Infinity Fabric NPU port @ `fclk = 2,000 MHz` |
| **Host DDR ↔ Shim** | Sustained Duplex R+W | **`60.8–67.2 GB/s`** | Requires simultaneous Read + Write overlapping (`full-duplex`), NOT serialized! |
| **Host DDR ↔ Shim** | Repeated MALL-hot KV Stream | **`45.8–56.0 GB/s`** | Measured `45.8 GB/s` across `236 MB` 10-layer 20K KV cache |
| **On-Chip Streams** | MemTile ↔ Core AXI4-Stream | **`8.0 B/cyc`** | `14.48 GB/s` per stream (`64-bit`); multicast free across 4 rows |
| **Horizontal Cascade** | Neighbor 512-bit Cascade | **`64.0 B/cyc`** | `4 cyc` hop; use **Post-MAC cascade** to avoid 7-col wavefront stalls |
| **L1 SRAM** | Per Compute Tile | **`64 KiB` (`8 × 8 KiB`)** | Dual loads to same 8 KiB bank add `+1 cyc` stall |
| **MemTile L2** | Per Column | **`512 KiB`** | Max **`6` S2MM + `6` MM2S** channels, max **`64` locks**, max **`48` BDs** (`0..23` even ch, `24..47` odd ch) |
| **Shim DMA** | Per Column | **`16` BDs, 4-deep TQ** | Linear BD factoring: `d0 <= 63, d1 <= 1023, d2 <= 1023` (in 32-bit words); ping-pong 2-task `TaskGroup`s to avoid TQ overflow |
| **Full-ELF PDI Tax** | `--expand-load-pdis` | **`85.3 + 107.0 + 1.680 × (pdi_kb - data_kb) + 1.14 × data_kb` µs** | Config bus `595 MB/s` for program memory + DMA/switch config (`R² = 0.9998`); core `.data` in the PDI goes at `~880 MB/s` (`1.12–1.18 µs/KB`, two kernel pairs that differ only in `.data`, 2026-12-12). Every launch rewrites the PDI, back to back or not |

## 2. Proven Anti-Patterns & Hardware Traps (Never Repeat!)

1. **`aie::inv(V64b)` & `aie::invsqrt(V64b)` Scalar Expansion Trap**:
   - AIE2P has **vector `vexp2`** (`16` lanes/cyc), but **NO vector `vinv`/`vinvsqrt`** — Peano expands `aie::inv(V64b)` into 64 scalar `inv` + `vextract.64` + `vpush.hi.64` (**`~105 cycles`**!).
   - **Fix**: For `SwiGLU`/`SiLU`, use 0-`inv` **Vector Chebyshev Minimax** for `1/(1+t)` on `t = exp2(-|g|*log2e) ∈ [0, 1]` (`~15 cyc`, `cos = 0.999992`!). For `RMSNorm`, compute `aie::invsqrt((bfloat16)msq)` on **1 scalar lane** (`1 cyc`), then broadcast!
2. **Accum Register Pressure Spill (`vst bm*3, [sp, -0x100]`)**:
   - AIE2P has 5 `dm` (2048-bit) accumulators (`dm0..dm4`). Calling 4× `cas_get()` before 4× `cas_put()` forces 5+ live accumulators → 256 B stack spill!
   - **Fix**: Pipeline `cas_put(aie::add(aXX, cas_get()))` one accumulator at a time (frees each `dm` immediately → zero spill!).
3. **Unrolled Hand-Scheduled ASM PDI Tax Trap**:
   - Unrolling `NQC = 8` in `gen_qwen4_w8_asm.py` creates `10.2 KB` `.o` → `381 KB` PDI (`+450 µs/call` PDI tax vs `115 KB` compact PDI!).
   - **Fix**: Roll the outer `NQC` loop so ASM stays `< 2.5 KB` (`~125 KB` PDI) — **both 85% VMAC AND minimal PDI!**
3b. **Initialized core data is PDI, every launch (LUT tables)**:
   - A core's `.data` (e.g. two 8 KiB sigmoid tables, the second `alignas(16384)` so the pair sits in different 16 KiB quarters) is written into the PDI with all its alignment padding: `24 KB` per core. `gdn_onorm` (32 cores) carried `772 KB`, `hc_upgm` (16 post cores) `387 KB`. Moving the tables to `.bss` does not help: aie-rt `XAie_LoadElf` writes the zeros into the CDO too.
   - **Fix (streamed tables)**: put the 16 KiB of tables in a BO the host writes once (NT stores + `sfence`), send it by DMA at the start of each launch (a spare shim MM2S channel: broadcast `ObjectFifo` to the 4 cores of a column, or 2 extra objects on an existing META stream), and copy each 8 KiB object into an IRON `Buffer(t_ty, mem_bank=1)` / `Buffer(t_ty, mem_bank=2)` (uninitialized buffers are not in the PDI). Measured: `gdn_onorm` PDI `1028 → 270 KB`, `-0.86 ms` per launch; `hc_upgm` `596 → 221 KB`, `-0.43 ms` per launch; outputs bit-identical.
   - **Trap**: pinning only the tables lets the allocator put the fp32 sum (loaded and stored every step) in the same quarter as one table: `+3%` kernel time from the `vldb.4x64` / `vlda` bank collisions. Pin the hot scratch too (`Buffer(ac_ty, mem_bank=3)`), then check `llvm-readelf -s` on one core ELF.
4. **`A_RESIDENT=1` Lock Overflow at `P >= 6`**:
   - Per-`(row, pass)` resident locks allocate `2 × 4 × P` MemTile locks → overflows `64` locks at `P = 8`!
5. **`host_only` BO Non-Coherence**:
   - Verified empirically on Strix Halo (`cos = 0.4499` without `bo.sync` vs `0.999996` with `bo.sync`): `amdxdna` `host_only` BOs require honest `bo.sync(to_dev/from_dev)`.
6. **Half-Duplex Read-then-Write Serialization**:
   - Reading all input chunks before writing any output chunk leaves Write Shims idle during Read and Read Shims idle during Write (`4.86 ms` half-duplex vs `~3.2 ms` full-duplex!). Emit outputs concurrently during input consumption whenever possible.
7. **`OMP_WAIT_POLICY=ACTIVE` PPT Steal & OpenMP Thread-Team Thrashing**:
   - Active 32-thread OpenMP spinning burns `~25–40 W` during NPU execution, throttling `npuclk` and stealing LPDDR5X bandwidth. Calling `omp_set_num_threads(...)` dynamically between layers adds `+23 ms` team-teardown overhead.
   - **Fix**: Set `OMP_NUM_THREADS=16 OMP_PROC_BIND=close OMP_PLACES=cores GOMP_SPINCOUNT=10000` **BEFORE** `import numpy` / `ctypes.CDLL` (one pinned thread per physical Zen 5 core, zero migration, fast MoE wakeups, low PPT burn!), and use single-thread `pyxrt.run.start()` overlap (NEVER `ThreadPoolExecutor` + OpenMP!).

## 3. V11–V14 Silicon-Verified Breakthrough Laws (Qwen4-35B-A3B 20K -> 3,566.7 tok/s Pure NPU-Only!)

1. **Strix Halo 32 MiB MALL Residency Law (`qsa_fa` V11)**:
   - Working sets `< 32 MiB` (e.g., 2-KV-head GQA 20K KV cache = `23.67 MB`) remain 100% resident in Strix Halo's 32 MiB MALL (`~150+ GB/s` across 8 Shims), completely lifting the `55.3 GB/s` LPDDR5X KV-restreaming wall so `qsa_fa` B=6 II=6 becomes pure `R4_CORE_VLIW_HEX_ASM` bound (`138.7 ms/L`, `2.41×` vs V9!).
2. **Strix Halo `pyxrt.bo(host_only)` Hardware Coherence Laws (Verified across 188.7 MB × 5 patterns)**:
   - Normal cached CPU writes/reads to `host_only` BO are **NOT** snooped by Shim DMA (`cos ≈ 0.000` without `bo.sync`).
   - **NT-Store Zero-Sync-To-Device Law**: Writing a `host_only` BO via 100% `_mm512_stream_si512` + `_mm_sfence()` bypasses CPU caches straight to DRAM and is **100% bit-exact coherent with NPU DMA without post-write `bo.sync(to_dev)`**!
   - **Pre-Run `sync(from_dev)` Overlap Law**: Calling official `out_bo.sync(XCL_BO_SYNC_BO_FROM_DEVICE)` **BEFORE** launching the producer NPU kernel (overlapped behind an earlier NPU kernel such as `moe_gu_p1`) invalidates stale CPU cache lines for **0.0 ms exposed cost**!
3. **Adjacent-Tile Shared-L1 `ObjectFifo(depth=2)` Eliminates Cascade Serialization (`hc_fused` V14C)**:
   - Replacing inter-column hardware cascade between `Tile(2/6, r)` and `Tile(3/7, r)` with a neighbor Shared-L1 `ObjectFifo(a_blk, depth=2)` runs Col 0/1 ∥ Col 2 ∥ Col 3 concurrently, cutting `hc_fused` from `16.01 ms → 10.30 ms` (100% LPDDR5X full-duplex `78.0 GB/s` bound!).
4. **1-Cycle Hardware `bfp16ebs8 → FP32/BF16` Decode via Constant `ID8X8` Matrix**:
   - `mul_8x8_8x8T(x_bfp, id8x8_bfp)` (with constant 8×8 `0x3f80` bf16 identity matrix) decodes 64 `bfp16ebs8` values in 1 cycle (`cos = 0.9999+`), unlocking direct BFP16EBS8 `conv1d_k4_bfp` (`78–79 GB/s` full-duplex, `-152 ms`), `swiglu_bfp`, and zero-copy `hc_down_red`.
5. **Bank-Disjoint `ST (cmh, cml)` vs `LDA (cml, cmh)` & Zero-Spill `V64b` Tail Kernels**:
   - When `p2 = p4 + 512` (`512 % 256 == 0`), issuing `ST` in `(cmh, cml)` order while `LDA` issues in `(cml, cmh)` order makes all overlapping L1 accesses 100% bank-disjoint at 0 extra cycles.
   - Keeping 6× `V64f` (2048-bit) live in tail kernels triggers 88+ stack spills; switching scaling to `V64b` (1-reg) dropped `hc_down_red` to `1.13 ms` (`58.2 GB/s` Read = `97%` peak!).
6. **Hardware FIFO Pinning & 5-Accumulator `II = 6` VMAC Peak (`update_state_bfp_asm`)**:
   - AIE2P hardware pins `lf0 → p0`, `lf1 → p1`, `sf → p2`; `vlda/vldb.pop.576` writes `ex` in `E7` (`+7` cyc) and `vconv.bfp16ebs8.fp32` writes `ex` in `E4` (`+4` cyc), allowing 5 accumulators (`dm0..dm4`) to hit 100.0% VMAC peak (`6` VMACs/kb on distinct `mod 6` slots `{0,4,2,1,5,3}`, `cos = 0.99962`, `nan = 0`).
7. **Two-Half Double-Buffered MoE (`P=1`) + Post-MoE `hc_fused_p40` Overlap**:
   - Splitting compute-bound `moe_gu/moe_dn` (`P=2 → 2×P=1`) and Post-MoE `hc_fused` (`P=80 → 2×P=40`) hides 100% of Half-1 gather, 100% of `bo.sync`, 100% of Half-0 scatter-reduce, and 100% of Half-1 scatter-reduce behind NPU kernels, shrinking total host glue + sync from `860 ms → 110–126 ms` (`7.80×`, only `2.9%` E2E overhead over `all_compute`!).

## 4. V15 Silicon-Verified Laws (Qwen4-35B-A3B 20K -> 3,927.1 Compute / 3,811.2 Full-E2E tok/s, 0% GPU!)

1. **LPDDR5X Asymmetric Read/Write Convex-Hull Law (`gdn_wy` V15 = `98.54%` of `R1_DDR` Floor)**:
   - Pure Read (`55.3 GB/s`), Pure Write (`46.0 GB/s`), and 50/50 Full-Duplex (`78.0 GB/s`) define a zero-free-parameter convex polygon:
     `alpha_rw = 2*55.3/78.0 - 1 = 0.4179`, `alpha_wr = 2*46.0/78.0 - 1 = 0.1795`,
     `t_ddr = max((R + alpha_rw * W) / 55.3, (W + alpha_wr * R) / 46.0)`.
   - Directly validated by `gdn_wy` (`2.12:1` R:W, `356.5 MB R + 167.8 MB W`): `SKIP_MAC` silicon floor = **`7.637 ms` (`68.65 GB/s`)**, convex hull predicts **`7.716 ms`** (`+1.0%`), and full V15 compute hits **`7.750 ms`** (`98.54%` of ceiling!).
2. **AIE2P L1 `4 × 16 KiB` `mem_bank` Dual-Load Port Law (Verified via ELF `nm -n` + Wave 2/3 Silicon)**:
   - Physical L1 SRAM (`0x70000..0x7ffff`) splits into **4 × 16 KiB** arbitration banks (`0x70000`, `0x74000`, `0x78000`, `0x7c000`):
     - **Same-bank `vlda + vldb`**: **`+1.00 cyc/overlap`** (eliminating same-bank SwiGLU constants on `moe_gu` saved `+95 cyc/NW`; conversely `moe_dn c3` shares Banks 0 & 1 between `a1` and `w1`!).
     - **Cross-bank 512-bit `vlda.pop/fill + vldb`** (W8 / QSA): **`~0.25–0.45 cyc/overlap`** dual-port arbitration.
     - **Cross-bank 256-bit `vlda.pop + vldb.unpack`** (MoE W4): **`~0.0 cyc`** cross-bank overhead (half-width unpack load).
3. **Proven `R2_STREAM` MemTile → Core Ceiling (`8.0 B/cyc`, `W8DBG=skip` Proof)**:
   - Running Dense W8 with `W8DBG=skip` (0 core compute) measured `1,098.7 cyc/NW` for `w_obj = 8,448 B` = exact `8,448 / 8.0 + 42.7 cyc = 1,098.7 cyc`, silicon-proving the 64-bit MemTile→Core stream width.
4. **Linux `amdxdna` `xrt::bo(host_only)` Demand-Paging + NT-Store Coherence Law (Wave 6 `llama.cpp`)**:
   - Newly allocated `xrt::bo(host_only)` pages are **demand-paged** by the Linux kernel; calling `bo.sync(TO_DEVICE)` before faulting skips unfaulted PTEs, and partial `_mm512_stream_si512` writes trigger kernel cached zero-fills on page fault, causing non-deterministic stale NPU DMA reads!
   - **Rule**: ALWAYS pre-fault newly allocated `host_only` scratch BOs with `std::memset(ptr, 0, bytes); bo.sync(XCL_BO_SYNC_BO_TO_DEVICE);`, AND for reused/resized dynamic scratch BOs (e.g. `llama.cpp` multi-tier MoE overflow BOs), issue exact-size `bo.sync(XCL_BO_SYNC_BO_TO_DEVICE, sz, 0)` (overlapped behind an active NPU run for ~0 ms exposed cost) to guarantee **100.000% bit-exact determinism**.
5. **Concurrent Zen 5 16T AVX-512 + XDNA2 NPU Shared LPDDR5X Fabric Ceiling**:
   - Empirically measured across all 3 overlapped E2E stages (`glue_gather_ovl`, `moe_dn`, `hc_fused`) at **`108.0 GB/s`** shared CPU+NPU DRAM bandwidth (`105 GB/s` L3-tiled NT-store gather).


## 5. V16 Live `llama-server` Full-Trunk Silicon Laws (2,255.6 Trunk / 2,107.7 Live HTTP tok/s, 0% GPU!)

1. **Strix Halo `amdxdna` `host_only` WB BO Mandatory `clflushopt` Law (CRITICAL — Proven by `PPL = nan`)**:
   - On Zen 5 + Strix Halo `amdxdna`, `host_only` BOs are WB-mapped and NPU Shim DMA reads DRAM directly without snooping CPU L1/L2/L3/MALL.
   - Removing `_mm_clflushopt` from `stream_copy_64` (using pure `_mm512_stream_si512` + `_mm_sfence()` even after a 1-time `invalidate_from_device` in `get_bo()`) produced **`PPL = nan`** on BOTH `1×8192` and `8×512` WikiText2!
   - **Optimal Coherent Pattern (Pass 4D, `-147 ms` on 21K!)**:
     - For **NPU-read `host_only` BOs**: split each tile copy into **Loop 1 (`_mm512_stream_si512` burst)** followed by **Loop 2 (pipelined `_mm_clflushopt`)** + `_mm_sfence()`. Eliminates Zen 5 WC-buffer serialization stalls while preserving 100% bit-exact coherence (`1×8192 = 7.8646`, `8×512 = 7.5120` exact!).
     - For **CPU-only scratch buffers** (e.g. Architecture Z `moe_y_flat` BF16): use pure `_mm512_stream_si512` (`stream_copy_64_cpu`) with **ZERO `_mm_clflushopt`**!
2. **Large-BO `clflushopt` DRAM Writeback-Buffer Drain / W→R Turnaround Law (`w8_hc_down_p84`)**:
   - Launching an `R1_DDR`-bound NPU read (`w8_hc_down_p84`, `198.2 MB` `bo_hcd_a`) immediately after 16 Zen 5 cores issue `3.1M` `clflushopt`s to those exact physical pages incurs **`~1.55 ms`** (`198.2 MB / 128 GB/s`) of DRAM writeback-buffer drain + W→R turnaround (`6.06 ms` live vs `4.33 ms` isolated `pyxrt`).
3. **16-Thread `invalidate_from_device` (`clflushopt` Read-Invalidate) Rates**:
   - Replaces slow single-threaded `xrt::bo::sync(FROM_DEVICE)` with parallel 16T `_mm_clflushopt` + `_mm_sfence()`: **`~170 GB/s`** on L2/L3-hot reused BOs (`bo_qkv_y`, `bo_out_y`) and **`~320 GB/s`** on clean uncached NPU-written BOs (`bo_hcu_y`, `bo_go`).
4. **Live `llama-server` Outside-Trunk Envelope (`~662 ms` @ 21K)**:
   - Even with 100% pure-NPU 40-layer trunk (`9,378.2 ms`), `--spec-type draft-mtp --spec-draft-n-ubatch 512` runs the 1-layer `blk.40` GPU MTP drafter prefill across `42 × 512` chunks + tokenization/HTTP (`~662 ms`), preserving `109.5 tok/s` GPU MTP-3 decode (`acc 67.5%`).
