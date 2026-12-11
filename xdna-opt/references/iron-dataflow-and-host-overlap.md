# IRON / MLIR-AIE Dataflow, Merged-ELF & Strix Halo Host Overlap Cookbook

Battle-tested IRON dataflow topologies, compiler trap workarounds, Strix Halo `host_only` BO coherence laws, and Two-Half CPU+NPU overlap patterns that took **Qwen4-35B-A3B `L = 20,480`** from `1,617.5 → 3,566.7 tok/s` Full E2E (`0% GPU`, only `2.8%` total host overhead!).

---

## 1. IRON / MLIR-AIE Dataflow Breakthroughs

### A. Adjacent-Tile Shared-L1 `ObjectFifo(depth=2)` Beats Cascade for Multi-Stage Fusion (`hc_fused` V14C)
- **Problem**: Feeding `Col 2 (add+pack)` → `Col 3 (hc_down)` via horizontal cascade serialized Col 2 and Col 3 (`27.0M cyc`, `16.01 ms`).
- **Fix**: Place a direct neighbor **`ObjectFifo(ablk_ty, depth=2)`** between adjacent tiles `Tile(2, 2+r)` and `Tile(3, 2+r)` (and `Tile(6, 2+r) → Tile(7, 2+r)`). Because adjacent AIE2P compute tiles share direct L1 SRAM access, Col 0/1 (`w8_mac`) ∥ Col 2 (`add+pack`) ∥ Col 3 (`hc_down_kb32_rp4_asm`) execute **100% concurrently** (`27.0M → 14.1M cyc`, `16.01 → 10.30 ms`, 100% LPDDR5X full-duplex bound!).
- **Zero-Copy Producer→Consumer Chaining**: Emit auxiliary scalars (`sum_sq`) as block 0 (`sq0`) inside `hc_fused`'s output BO `YP` so `hc_down_red` reads `hc_fused`'s `YP` BO directly with **zero host copy or sync**!

### B. MemTile `P`-Pass Weight Replay Patching (`patch_replay_chains`)
- Never use `A_RESIDENT=1` with per-pass locks when `P >= 6` (allocates `2 × 4 × P` locks → overflows MemTile's `64`-lock ceiling at `P = 8`!).
- Instead, emit `depth=1` MemTile `w3` / `wd3` ObjectFifos and patch the lowered MLIR MemTile DMA BD chain to replay the resident weight chunk `P` times via **`chain` BDs × `lock_cnt <= 63`** (`P = 40`: `chain=1, lock_cnt=40`; `P = 80`: `chain=2, lock_cnt=40`), reusing free BD IDs from `[2..23]` (even channel) or `[24..47]` (odd channel).

### C. L1 Budget & Stream Roof Closures
- **`A1_DEPTH=2`**: Double-buffering core activation `a1` completely hides pass-boundary A1 DMA behind W8/MoE compute.
- **`YS=2` / `YS=4` Multi-Shim Output Drains**: Splits output rows across 2 or 4 Shims to eliminate `R2_STREAM` / write-shim bottlenecks (critical on `moe_gu`, `moe_dn`, `hc_fused`).
- **L1 State Halving**: Shrinking GDN state `32 → 18 KiB` (`double-bfp16ebs8`) unlocked `qk1 depth=2` ping-pong (`LOCK_STALL`: `3,085 → 20 cyc`). Shrinking QSA FA `st` to single-BF16 O (`4,608 B`) unlocked `B = 6` Q-batching (`6×` less KV stream & `NHEX = 214` single-launch 20K!).
- **32 MiB MALL Residency Design Principle**: Keep repeated broadcast working sets (e.g., GQA 2-head 20K KV cache = `23.67 MB`) strictly **`< 32 MiB`** so all 8 Shims hit Strix Halo's MALL (`~150+ GB/s`) instead of `55.3 GB/s` LPDDR5X!

### D. Single-Launch Multi-Kernel Merged ELF (`qwen4_20480_v14.elf`)
Merge all operators into **one** persistent ELF so XRT keeps a single `hw_context` and swaps PDIs in `~0.3–1.0 ms`:
```bash
aiecc --unified --peano="$PEANO_INSTALL_DIR" \
  --get-full-elf --full-elf-name=merged.elf \
  --tmpdir=elf.prj --reclaim-runtime-bds --expand-load-pdis merged.mlir
```
- Rename each `aie.device` `sym_name` to `@<op>` via MLIR Python IR (`StringAttr.get(name)`) and ensure the first op of `aie.runtime_sequence` is `aiex.npu.load_pdi {device_ref = @<op>}`.
- **CRITICAL TRAP — Do NOT omit `load_pdi` (`@sequence_nopdi`)**: Calling a second `aie.runtime_sequence` without `aiex.npu.load_pdi` inside a merged ELF fails on silicon with `ERT_CMD_STATE_ERROR` because merged-ELF dispatch expects PDI/column initialization state per sequence.

### E. IRON / MLIR Compiler Traps (Never Repeat!)
1. **Python `if` inside IRON `range_()`**: Python conditionals evaluate at trace time, NOT runtime! Explicitly unroll `iter == 0` outside `for _ in range_(1, N)` (e.g. `nw_is_zero=1` / `do_acc=0` on `grp=0`, then `range_(1, NGRP)` with `0`/`1`).
2. **Shim BD 3D Factoring**: Every Shim `TensorAccessPattern` must factor `n_bytes // 4` (32-bit words) into `d0 <= 63, d1 <= 1023, d2 <= 1023`.
3. **MemTile Hard Caps**: Max **`6 S2MM + 6 MM2S`** DMA channels, max **`64` locks**, max **`48` BDs** (`0..23` even, `24..47` odd), max **`512 KiB`** SRAM per column.
4. **BO Size Parsing Regex**: Lowered MLIR `aie.runtime_sequence(...)` contains nested `loc(...)` parentheses — match the whole line (`if "aie.runtime_sequence" in ln: re.findall(r"memref<(\d+)x(ui8|i8|i16|bf16|i32|f32)>", ln)`), NEVER a naive `\([^)]*\)` regex!
5. **`iron.jit` Content-Hash Cache-Busting Trap (Wave 4)**: `iron.jit` caches compiled `xclbin`s by hashing the `params` dict **strings only** (filename path, NOT file content!). Recompiling an ASM `.o` at the same path silently reuses the stale `xclbin`! Always embed an 8-char sha256 digest of the `.o` into its filename (e.g. `gdn_v15_<sha8>.o`).

---

## 2. Strix Halo `host_only` BO Coherence & Zero-Sync Laws

Empirically verified on Strix Halo across **188.7 MB × 5 distinct random patterns** and C++ `llama.cpp` WikiText2 determinism gates:
1. **Cached CPU Writes Are NOT Coherent (`cos ≈ 0.000`)**: Normal cached CPU writes to `pyxrt.bo(..., host_only, 0)` stay dirty in Zen 5 caches and are NOT snooped by XDNA2 Shim DMA.
2. **NT-Store Zero-Sync-To-Device Law (`max_err <= 0.012`, Bit-Exact BFP16)**:
   - Writing a **pre-faulted**, 64-byte-aligned `host_only` BO via **100% `_mm512_stream_si512` + `_mm_sfence()`** bypasses CPU caches straight to DRAM and is **100% hardware-coherent with XDNA2 Shim DMA without calling post-write `bo.sync(XCL_BO_SYNC_BO_TO_DEVICE)`**!
   - Always check `((uintptr_t)dst & 63u) == 0` and ensure every byte of the written tile goes through `_mm512_stream_si512` + trailing `_mm_sfence()`.
3. **Demand-Paging & Reused/Resized Dynamic BO Trap (Wave 6 `llama.cpp` Fix)**:
   - Newly allocated `xrt::bo(host_only)` pages are demand-paged by Linux; calling `bo.sync(TO_DEVICE)` before faulting skips unfaulted PTEs, and partial NT-store writes cause cached zero-fills on page fault, producing non-deterministic NPU reads!
   - **Mandatory C++ Rule**: Always `std::memset(ptr, 0, bytes); bo.sync(XCL_BO_SYNC_BO_TO_DEVICE);` on BO creation. For dynamically resized/reused scratch BOs (like `llama.cpp` 5-tier adaptive `P`-replay MoE overflow BOs), call exact-size `bo.sync(XCL_BO_SYNC_BO_TO_DEVICE, sz, 0)` (overlapped behind an active NPU run) to guarantee 100.000% bit-exact determinism across runs.
4. **Pre-Run `bo.sync(from_dev)` Zero-Exposed-Cost Law**:
   - Calling official `out_bo.sync(XCL_BO_SYNC_BO_FROM_DEVICE)` **BEFORE** launching the producer NPU kernel (overlapped behind an earlier compute-bound NPU kernel like `moe_gu_p1`) invalidates stale CPU cache lines for **`0.0 ms` exposed cost**, guaranteeing fresh NPU output immediately when the producer finishes!

---

## 3. Two-Half Double-Buffered Pipelining & Zen 5 AVX-512 Host Glue

### A. Two-Half Overlap Topology (`860 ms → 126 ms`, `6.83×` Glue Reduction!)
Split token-independent MoE (`P=2 → 2 × P=1`) and Post-MoE HC (`P=80 → 2 × P=40`) into Half 0 (`0..L/2`) and Half 1 (`L/2..L`) using double-buffered BOs (`a0/a1`, `y0/y1`, `hc_h0/hc_h1`):
1. `swiglu_bfp` + `shexp_down` (NPU) **∥** Half-0 NT-store gather (`3/8` + `5/8` cols)
2. `moe_gu_p1(Half 0)` (NPU) **∥** Half-1 NT-store gather + `md1_y0.sync(from_dev)`
3. `moe_gu_p1(Half 1)` (NPU) **∥** `md1_y1.sync(from_dev)`
4. `moe_dn_p1(Half 0)` (NPU) → `moe_dn_p1(Half 1)` (NPU) **∥** Half-0 scatter-reduce
5. `hc_fused_p40(Half 0)` (NPU) **∥** Half-1 scatter-reduce → `hc_fused_p40(Half 1)` + `hc_down_red_p40(H0 & H1)`
- **Result**: 100% of Half-1 gather, 100% of `bo.sync`, 100% of Half-0 scatter, and 100% of Half-1 scatter are hidden behind NPU kernels (`glue_moe_scat = 0.0 ms`, total E2E overhead = `162.8 ms` = **`2.8%`**!).

### B. Zen 5 AVX-512 Memory Glue Engineering Laws
- **L3-Tiled Gather (`c` Outer Loop)**: Keeping the column loop `c` **outer** restricts all 16 threads to the same `5.9 MB` slice of `x_bfp_scratch` (100% resident in Zen 5's 32 MiB L3!) while streaming branchless `ZERO_ROW` + `copy9` into a 64B-aligned L1 stack tile, then flushing via `_mm512_stream_si512` (`88–90 GB/s`).
- **4-YMM Zero-Lane-Cross Native BFP16EBS8 Scatter-Reduce**: Keep 4 independent `__m256` accumulators (32 floats = 4 blocks) in registers with 1-uop `vbroadcastss` fused `wk * BFP_EXP_LUT[e]` scales (zero cross-lane `vinsertf32x8` port-5 stalls!), quantize to `bfp16ebs8` into a 64B-aligned `row_out[2304]`, and NT-store (`cos = 0.999965, nan = 0`).
- **Zen 5 Anti-Patterns (Measured Regressions — Never Repeat!)**:
  - **Overlapping 16B stores** (`storeu` at stride 9): triggers Zen 5 store-forwarding stalls (`4.33 → 5.50 ms`). Stick to clean `copy9` (8B+1B).
  - **Sorted-Scatter** (`1.31 MB/thread` `acc_buf`): causes 8× L3 read/write thrashing (`6.4 → 7.55 ms`).

### C. OpenMP PPT & Core-Pinning Law (CRITICAL on Shared-PPT APUs!)
Always set these environment variables **at the very top of Python BEFORE `import numpy` or `ctypes.CDLL`** (OpenBLAS initializes `libgomp` on `import numpy` and ignores later `os.environ` changes!):
```python
os.environ.setdefault("OMP_NUM_THREADS", "16")      # 1 thread / physical Zen 5 core (avoid 32T SMT +25W PPT burn!)
os.environ.setdefault("OMP_PROC_BIND", "close")     # Zero OS thread migration
os.environ.setdefault("OMP_PLACES", "cores")
os.environ.setdefault("GOMP_SPINCOUNT", "10000")    # Fast MoE barrier wakeups (<1 us) without long idle spin!
```
- **NEVER** call `omp_set_num_threads(...)` dynamically between layers (`+23.4 ms` team teardown/respawn penalty!).
- **NEVER** use `GOMP_SPINCOUNT=0` across 160+ short barriers (`+24 ms` Linux `futex_wait` wake storms), and **NEVER** allow default 32-thread `GOMP_SPINCOUNT=300000` (`+25–40 W` idle spin steals Strix Halo PPT budget and throttles `npuclk`!).
- **NEVER** spawn `ThreadPoolExecutor` alongside OpenMP (dual-pool spin-lock!); use single-main-thread async `pyxrt.run.start()` + `r.wait()`.


---

## 4. V16 Live `llama-server` Full-Trunk C++ Architecture (`xdna-full-prefill-qwen4.cpp`)

1. **60-Kernel Multi-Length Merged Persistent ELF (`qwen4_llama_prefill_v16.elf`, `30.36 MB`)**:
   - Combines 4 sequence tiers (`P = 2 / 16 / 32 / 84` = `512 / 4,096 / 8,192 / 21,504` tokens) across 8 Dense W8 projections, 4 Stateful GDN WY (`gdn_wy_c32..c1344`), 4 Block-Sparse V14.1 QSA FA (`qsa_fa_h6..h224`), and **20 Stage C 10-Tier Dynamic MoE W4** kernels (`b64rp2`, `b16rp4`, `b64rp4`, `b64p1`, `b32p2`, `b64p2`, `b32p3`, `b16p4`, `b16p6`, `b8p8`) in ONE persistent `xrt::elf`!
   - Lets `llama-server` run with tiny **`-ub 512`** (minimal GPU VRAM reservation) + **`-b 24576`** while the NPU full-trunk expands `eff_ubatch` to single-shot `21,504` tokens!
2. **Architecture Z Lossless Native AVX-512 BF16 Flat MoE Unpack (`moe_y_flat`)**:
   - Because AIE2P `BFP16EBS8` has an 8-bit exponent + 7-bit magnitude (identical range/precision to IEEE BF16!), unpacking `moe_dn` outputs into a flat `[M*8, 2048]` BF16 buffer via `_mm512_cvtne2ps_pbh` is **100% lossless (`max_diff <= 1e-6f` across all 40 layers)**.
   - Eliminates all atomic scatter contention, uses pure-NT `stream_copy_64_cpu` (**ZERO `clflushopt`** because `moe_y_flat` is CPU-only!), overlaps behind NPU `moe_dn` (`wait = 207 ms / 40L`), and defers 39/40 layers' weighted combine (`defer_combine=true`) into the next layer's `hc_prep`!
3. **FP16 `res_hc` + Layer-39 Direct FP32 Flush (Record PPL + `-350 ms` DRAM Savings)**:
   - Keeping the 4-branch Hyper-Connection residual `res_hc` (`[4, M, 2048]`) in **FP16** (`346 MB` vs `693 MB` FP32) cuts 80× `hc_prep`/`hc_post` DRAM bandwidth in half, while flushing Layer 39's final combine directly in **FP32** into `eng.ple_normed` (`final_f32_out`) feeds full-precision activations into `hc_head` & `h_nextn_dev` — delivering the **best WikiText2 PPL of the entire project (`8×512 = 7.5120`, `1×8192 = 7.8646`)**!
4. **Split-NT + Pipelined `clflushopt` + L1D-Friendly `hc_prep` (`-147.4 ms` Trunk in Pass 4D)**:
   - Separating `stream_copy_64*` into Loop 1 (`_mm512_stream_si512` burst) + Loop 2 (`_mm_clflushopt` burst) eliminates Zen 5 WC-buffer stalls without violating Strix Halo's mandatory `amdxdna` `host_only` coherence law.
   - Flipping `hc_prep` BFP16 quantization to `r`-outer / `kb`-inner keeps the active row in L1D.
5. **Host Glue Breakthroughs (`emb+ple` `16.3×`, `qsa_idx` `2.58×`)**:
   - **8-Thread Parallel `madvise(MADV_WILLNEED)` PLE Prefetch**: cuts mmap page-fault stalls during 40-layer random vocab PLE gather from `1,565 → 96.3 ms` (`16.3×`!).
   - **Run-Coalesced SDMA KV Write + AVX-512 FP16 QSA Indexer**: batches contiguous KV spans into single `ggml_backend_tensor_set` SDMA transfers (`23.2 ms / 10L`) and vectorizes 4-head pooled indexer GEMM + top-K (`996 → 386 ms`, `2.58×`!).

---

## V18 (12-12): Cascade-Fused GEMM Epilogue and the Shim Stride Limit

- **GEMM + element-wise epilogue on two cores**: when a GEMM output needs an element-wise combine with another large
  input (HC gated mean: `sum_s xn_s * sigmoid(gate_s)`), run the GEMM on core `(2j, r)` and cascade its fp32 tiles to core
  `(2j+1, r)`, which streams the extra input from its own ObjectFifo and writes the final BFP16 tile. Permute the
  weight rows so the tiles that combine arrive back to back (the 4 streams of the same 32 dims). The epilogue core
  must stay under the GEMM core's tile time (`~6,600 cycles` per tile for `hc_upgm` at P = 84, DDR-bound).
- **Shim BD stride limit**: a stream stride above `2^20` words (4 MiB) cannot be expressed in one BD dimension. The
  stream-major `hcd_a [s][c][P]` layout needed `49.5 MB`; the pass-major `[c][P][rcore][rp][s][4608 B]` layout keeps
  every stride small (`w8_hc_down2` reads it bit-exact with `w8_hc_down`).
- **Lean live test server**: `QWEN4_MMPROJ=/nonexistent QWEN4_DECODE_SHADOW= QWEN4_CTX=32768` saves the headroom that
  the extra BOs of an A/B need (12-12: the full test server tripped a 6 GB MemAvailable guard; lean: min 8.3 GB).
