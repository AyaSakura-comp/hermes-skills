---
name: xdna-opt
description: >-
  End-to-end closed-loop AMD XDNA2 (AIE2P / Ryzen AI MAX+ 395 Strix Halo 8x4 NPU)
  kernel and full-model optimization methodology: hardware EventTime/EventPC & SMU
  profiling, Peano ELF/ISA VLIW/spill/FIFO-pinning auditing, xdna2-pipe-sim roofline
  modeling, mandatory simulator re-calibration whenever sim-vs-silicon diverges,
  IRON/MLIR-AIE dataflow & Peano C++/ASM co-design, NT-store zero-sync host coherence
  & Two-Half pipelining, and honest cold-bank silicon verification (0% GPU, pure NPU).
  Use whenever optimizing XDNA2/NPU workloads, closing NPU roofline gaps, pushing NPU
  Prefill/GEMM/MoE/FlashAttention/GDN TPS, calibrating xdna2-pipe-sim, or invoked via /xdna-opt.
metadata:
  hermes:
    tags: [amd, xdna2, aie2p, npu, iron, mlir-aie, peano, roofline, simulator, optimization, profiling, prefill]
---

# XDNA2 (`AIE2P` / Strix Halo) Closed-Loop Optimization Playbook (`/xdna-opt`)

Battle-tested **Profile → Model → Optimize → Audit ISA → Verify FP32 → Measure Silicon → Re-Calibrate Simulator → Loop** methodology for pushing 100% Pure AMD XDNA2 NPU-Only (`0% GPU`) LLM inference toward hardware silicon rooflines.

Proven end-to-end on **Qwen4-35B-A3B (40 layers = 30 GDN + 10 QSA, 256-expert top-8 MoE)** on Strix Halo `AIE2P 8×4`:
- `L = 512` (V4 → V6): `812.8 → 924.6 tok/s` (`98.3%` of Full-ELF roofline, simulator 40L error `-0.33%`)
- `L = 4,096` Pure NPU-Only (V9, 0% GPU): `2,786.4 tok/s` (`11ops`), `2,184.4 tok/s` (`14ops`), `2,047.9 tok/s` (`Full E2E` @ `64.3 W`)
- `L = 20,480` Continuous Single-Loop Pure NPU-Only (V9 → V14 → **V15**, 0% GPU, 17-kernel merged ELF):
  - **All-Compute (13 pure-NPU ops)**: `1,697.0 → 3,670.7 →` **`3,927.1 tok/s`** (`5,215.0 ms`, **`2.31×`**, `64.5 W`, Real-ELF Sim **`-0.33%` err / `1.25%` MAPE**)
  - **Full E2E (incl. real MoE gather/scatter + `bo.sync`)**: `1,617.5 → 3,566.7 →` **`3,811.2 tok/s`** (`5,373.7 ms`, **`2.36×`**, `76.0 W`, Real-ELF Sim **`-0.40%` err / `0.87%` MAPE**)
- **Live Production Hybrid `llama.cpp-qwen4-npu-gpu` (`:8014`, V16 Pass 4D, 60-Kernel Merged ELF)**:
  - **0% GPU Shaders in Prefill** (`LLAMA_XDNA_FULL_PREFILL=1`, `BATCH=24576`, `UBATCH=512`, `gfx_act_med = 1.0%`, `npuclk = 1,786–1,806 MHz`, `105 W`):
    - **21K Internal Full-Trunk**: **`9,378.2 ms` (`2,255.6 tok/s`)** — Real-ELF Sim `qwen4_v16_llama_emulator.py`: **`-0.18%` err / `0.95%` 14-bucket MAPE**!
    - **21K Live HTTP E2E (`prod`)**: **`10,040.3 ms` (`2,107.7 tok/s`, `1.80×` vs V15 Single-Op `1,172.5 tok/s`)** — Real-ELF Sim **`-0.17%` err**!
    - **4K Live HTTP E2E**: **`1,640–1,688 tok/s`** (`1.43×` vs V15 Single-Op `1,184 tok/s`).
  - **V17 MoE host fix (2026-12-11, `LLAMA_XDNA_MOE_SCHED=1` + `LLAMA_XDNA_MOE_PLAN=3`)**: live HTTP 21K `10,078 -> 9,775 ms` (`2,100 -> 2,166 tok/s`, same-window A/B, hash-identical); the live-vs-standalone MoE gap is launch count + padding, not routing skew. See `references/simulator-calibration-and-verification.md` section 6.
  - **V18 HC pipeline + BFP16 staged rows (2026-12-11, default on; `LLAMA_XDNA_HC_PIPE=0` / `LLAMA_XDNA_MOE_FLAT_BFP=0` turn them off)**: CPU HC steps of one token chunk overlap the NPU runs of another; live HTTP 21K `9,854 -> 9,224 ms` (`2,148 -> 2,294 tok/s`, 4-arm interleaved A/B, trunk output hash identical). Shared CPU+NPU DDR measured at `109 GB/s`. See `references/simulator-calibration-and-verification.md` section 8.
  - **V20-V22 (2026-12-12, lean test server, interleaved A/B)**: GDN gated RMSNorm on the NPU (`gdn_onorml`, hi/lo bf16 products, PPL `5.4536 -> 5.4476`) and the LUT tables of `gdn_onorml` / `hc_upgml` sent by DMA instead of as PDI `.data` (bit-identical): 21K HTTP `8,172 -> 8,023 ms` (`2,638 tok/s`). Live roofline T2 = `5,814 ms` (`3,640 tok/s`); `xdna2-pipe-sim` README section 16.
  - **100% Untouched RDNA 3.5 GPU MTP-3 Decode**: **`109.5 tok/s`** (`acc 170/252 = 67.5%`).
  - **Record WikiText2 PPL Accuracy**: **`8×512 = 7.5120`** (`<= 7.55` PASS) and **`1×8192 = 7.8646`** (`<= 7.90` PASS), `0%` dropped MoE tokens.

## Division of Labor with Sibling Skills

| Skill | Use it for |
|---|---|
| `amd-llm-wiki` | Static XDNA2 / AIE2P ISA & tile microarchitecture lookup before theorizing |
| `xdna-programming` | General IRON / Triton-XDNA / pyxrt setup, API syntax, and PyTorch integration |
| **`xdna-opt` (this)** | **Closed-loop performance engineering**: EventTime/EventPC/SMU profiling → `xdna2-pipe-sim` 6-roof diagnosis → Peano C++/ASM & IRON dataflow co-design → ISA/spill audit → FP32 accuracy gate → honest silicon A/B → **mandatory simulator re-calibration on any `> 3%` miss** |

---

## Core Assets & Reference Playbooks (Read On Demand!)

Always activate the NPU toolchain first (and NEVER use `cd` in terminal commands):
```bash
source /home/chihmin/src/Triton-XDNA/npu-env.sh
```
Use `/usr/bin/python3` for `matplotlib` plotting (the NPU venv omits `matplotlib`).

### Deep Reference Guides (Full Know-How Inside This Skill!)
- **[references/hardware-ceilings.md](./references/hardware-ceilings.md)** — Strix Halo `AIE2P` physical ceilings, 32 MiB MALL residency law, 3-term LPDDR5X (`55.3 R / 46.0 W / 78.0 RW GB/s`), PDI config-bus law (`595 MB/s`), and every hardware trap / anti-pattern.
- **[references/aie2p-vliw-asm-playbook.md](./references/aie2p-vliw-asm-playbook.md)** — Peano AIE2P ISA & hand-scheduled VLIW ASM cookbook: hardware FIFO register pinning (`lf0→p0, lf1→p1, sf→p2`), exact `E4`/`E6`/`E7` pipeline latencies, `Zero-QEY` fill-to-pop separation, 5-accumulator `II=6` modulo scheduling, bank-disjoint `ST (cmh, cml)` vs `LDA (cml, cmh)`, 1-cycle `ID8X8` `bfp16ebs8` decode, 0-`inv` Chebyshev minimax, Neumann matrix inversion, `V64f` vs `V64b` spill elimination, and post-compile ELF audit one-liners.
- **[references/iron-dataflow-and-host-overlap.md](./references/iron-dataflow-and-host-overlap.md)** — IRON / MLIR-AIE topology & Strix Halo host overlap cookbook: adjacent-tile Shared-L1 `ObjectFifo(depth=2)` replacing cascade (`hc_fused` V14C), MemTile `P`-pass replay patching, merged-ELF build & `@sequence_nopdi` trap, IRON `range_()` Python-`if` trap, `_mm512_stream_si512` + `_mm_sfence()` NT-store zero-sync coherence, pre-run `bo.sync(from_dev)`, Two-Half MoE/HC double-buffering (`860 → 126 ms`), L3-tiled gather & 4-YMM scatter-reduce, and OpenMP core-pinning (`OMP_NUM_THREADS=16`, set BEFORE `import numpy`).
- **[references/simulator-calibration-and-verification.md](./references/simulator-calibration-and-verification.md)** — `xdna2-pipe-sim` calibration manual (`qwen4_v14_emulator.py`, `< 3%` bucket MAPE / `< 1%` E2E err with ZERO fudge factors), outer `RP`-pair SW-loop + SwiGLU ZLOOP accounting, competing host GPU detection, FP32 accuracy gates, and the full V9→V14 per-bucket reference table.

### Local Repos
- **Simulator & Hardware Tracer**: `/home/chihmin/src/xdna2-pipe-sim` (`https://github.com/AyaSakura-comp/xdna2-pipe-sim`) — `spec_db.py`, `elf_analyzer.py`, `mlir_parser.py`, `pipeline_sim.py`, `qwen4_real_emulator.py`, `qwen4_v9_emulator.py`, `qwen4_v14_emulator.py`, `qwen4_v15_emulator.py`, `qwen4_v16_llama_emulator.py`, `qwen4_moe_live_model.py` (live MoE per-bucket law), `qwen4_live_roofline.py` (live roofline tiers: physics floor, + unavoidable overheads, demonstrated kernels), `qwen4_hc_pipeline_model.py` (HC chunk-pipeline schedule model with the shared-DDR law), `plot_qwen4_v16_report.py`, `sim_moe_internal_pipeline.py`, `hw_trace_runner.py`.
- **Production Kernel Workspace**: `/home/chihmin/src/qwen4-npu-prefill` (`https://github.com/AyaSakura-comp/qwen4-npu-prefill`) — V4–V16 IRON designs, ASM generators (`gen_qsa_v12_asm.py` V14.1 bitwise-masked QSA ASM), C++ cores, `host_glue_2048.c`, `run_qwen4_20480_v15_npu_only.py`, `build_llama_prefill_v16_elf.py` (60-kernel merged ELF).
- **Live Hybrid `llama.cpp` (`:8014`)**: `/home/chihmin/src/llama.cpp-qwen4-npu-gpu` (`https://github.com/AyaSakura-comp/llama.cpp-xdna-npu`, standalone repo separate from GPU `AyaSakura-comp/llama.cpp`) — `src/xdna-full-prefill-qwen4.cpp` (V16 Full-Trunk 0%-GPU Prefill: 60-kernel ELF, V14.1 QSA ASM, 10-tier dynamic MoE + Architecture Z lossless BF16, FP16 `res_hc` w/ L39 FP32 flush, 8T `madvise` PLE prefetch, split-NT + pipelined `clflushopt`) + untouched RDNA 3.5 GPU MTP-3 Decode.

---

## The 7-Step Closed-Loop Optimization Protocol

Never optimize blindly. Execute this exact loop until the target TPS or calibrated physical roofline is reached:

### Step 1 — Clean Environment, Telemetry & Baseline Breakdown (Profile First!)
1. Verify clean NPU partitions AND zero competing host GPU load BEFORE measuring:
   ```bash
   /opt/xilinx/xrt/bin/xrt-smi examine -r aie-partitions
   # real shader work; gpu_busy_percent can read 100% on an idle GPU (a compute queue waiting on a signal)
   amdgpu_top -J -n 1 -s 300 | python3 -c "import json,sys; g=json.load(sys.stdin)['devices'][0]['GRBM']; print('gpu shader', max(g['Shader Processor Interpolator']['value'], g['Texture Pipe']['value']), '%')"
   sensors 2>/dev/null | grep -E "PPT:|Tctl:"
   ```
   Sample SMU (`npuclk_mhz`, `fclk_mhz`, `gfxclk_mhz`, `socket_w`, `gfx_act_pct`) via `R.SmuMonitor()` on every run.
   - **Rule**: Watch `socket_w`, `npuclk_mhz`, and real GPU shader activity (SPI / Texture Pipe, not `gpu_busy_percent`)! A competing `45–50 W` GPU task or 32-thread OpenMP busy-spin steals LPDDR5X bandwidth and throttles `npuclk` (`1810 → < 1750 MHz`), creating `+40 to +170 ms` false regressions.
   - **Rule**: Keep `0% GPU` (`gfx_act_pct <= 1.0%`, never import ROCm/HIP/GPU torch).
2. Capture a full per-op continuous monotonic `time.perf_counter()` wall-clock breakdown over all layers using **cold 8-bank DRAM weights** and **independent cold KV BOs** across ≥ 2 consecutive passes after clock-ramp warmup.

### Step 2 — Run `xdna2-pipe-sim` & Rank by `Time × Roofline Gap`
For a live server, rank gaps against the **live roofline** (`qwen4_live_roofline.py`), not a standalone kernel benchmark. Its tiers are: T0 physics floor; T1 = T0 + the overheads only the host can do (runs, padding, routing gather, token-order combine, token lookups), each priced with a measured law; T2 = best demonstrated kernels + those overheads. The standalone number leaves out live-only work, which put it `474 ms` below T2 at 21K. See [references/simulator-calibration-and-verification.md](./references/simulator-calibration-and-verification.md) §7.

Run `elf_analyzer.py`, `mlir_parser.py`, and `qwen4_v14_emulator.py` on the exact compiled ELFs and lowered MLIRs to classify every top bucket into the **6 XDNA2 Roofs**:
1. **`R1_DDR` (Host DDR ↔ Shim / 32 MiB MALL)**: `55.3 GB/s` Read, `46.0 GB/s` Write, `78.0 GB/s` Full-Duplex R+W sustained (`60 / 84.8` peak microbench); working sets `< 32 MiB` hit MALL (`~150 GB/s`). Fix via higher `RP`, MemTile `P`-pass `WB` replay, `B=6` Q-batching + MALL-resident KV (`23.67 MB`), `OUT_BFP=1`, direct BFP16EBS8 elementwise (`ID8X8` 1-cycle decode), or fusing adjacent DDR-heavy ops (`hc_up + resid_add + rms_hc_down`).
2. **`R2_STREAM` (MemTile ↔ Core AXI4-Stream)**: `8.0 B/cyc` (`14.48 GB/s`/stream). Fix via in-L1 operand reuse (`RP=4/8/10`, `B=6`), `YS=2/4` multi-shim drains, and `double-bfp16ebs8` / `OUT_BFP=1` compact formats.
3. **`R3_L1_LOCK` (L1 Bank Conflict / Lock Stall / Cascade Wavefront)**: Fix `depth=1` serialization via L1 state halving → `depth=2` ping-pong; replace serial multi-stage cascade with **adjacent-tile Shared-L1 `ObjectFifo(depth=2)`** (`hc_fused` V14C); use `A1_DEPTH=2` and bank-disjoint `ST (cmh, cml)` vs `LDA (cml, cmh)`.
4. **`R4_VLIW` (Peano Core Compute / Spills / Scalar Ops / FIFO Hazards)**: Consult [references/aie2p-vliw-asm-playbook.md](./references/aie2p-vliw-asm-playbook.md):
   - Eliminate `aie::inv` / `aie::invsqrt` loops (0-`inv` Chebyshev minimax, 1-lane scalar `invsqrt`).
   - Replace scalar triangular inversion with Matrix-Engine Neumann series `(I-L)(I+L²)(I+L⁴)`.
   - Replace `V64f` (4-reg) with `V64b` (1-reg) to kill stack spills (`88 → 12`).
   - Hand-schedule rolled (`< 2.5 KB` `.o`) Zero-QEY / 5-accumulator `II=6` ASM respecting hardware FIFO pinning (`lf0→p0, lf1→p1, sf→p2`).
5. **`R5_MAC` (59.31 TFLOPS Silicon Peak)**: `32 cores × 1,024 FLOPs/cyc × 1.81 GHz`. Once `VMAC% > 75–85%`, only algorithmic FLOP reduction (causal skipping, pruning) helps.
6. **`R6_PDI_XRT` (Control-Plane PDI Config DMA + XRT Tax)**: `t = 105.0 + 107.0 + 1.680 × (pdi_kb - data_kb) + 1.14 × data_kb` µs (`595 MB/s` config bus; core `.data` such as LUT tables is part of the PDI and goes at `1.14 µs/KB`). Every merged-ELF launch rewrites the PDI. Fix by single-launch `L=20,480` merged ELF (`5.3×` fewer reloads), rolled ASM `< 2.5 KB`, operator fusion, `-Os` on cold C++ helpers, and tables by DMA into `mem_bank`-pinned Buffers instead of initialized data (`qwen4_pdi_tax.py` lists the reload time per kernel).

### Step 3 — Audit Compiled Object / ELF ISA Immediately (Before Silicon!)
After EVERY Peano compile, inspect disassembly with `llvm-objdump` & `elf_analyzer.py` (exact commands in [references/aie2p-vliw-asm-playbook.md](./references/aie2p-vliw-asm-playbook.md)):
- Check stack spills (`[sp,`), out-of-line `jl` calls, scalar `inv`/`invsqrt`, ZLOOP `body_bundles` vs `vmac_per_iter`, PM size (`< 16 KiB`), L1 size (`<= 64 KiB` incl. stack), MemTile (`<= 512 KiB`, `<= 6 S2MM / 6 MM2S`, `<= 64 locks`, `<= 48 BDs`), and Shim BD 3D factoring (`d0<=63, d1<=1023, d2<=1023`).

### Step 4 — Mandatory FP32 Numerical Accuracy & Coherence Gate
Every new or modified NPU kernel MUST pass standalone real-silicon verification against exact FP32 NumPy reference before merging into the ELF:
- Dense W8 / HC Fused / HC Reduce / Conv1d / SwiGLU / Scatter-Reduce: **`cos >= 0.9997`**, `nan = 0`.
- Causal QSA FlashAttention: **`min_cos >= 0.999`** across ALL 16 Q heads.
- Chunked-WY GDN (`T = 512` exact per-token recurrence): **`min_cos >= 0.9995`**, `nan = 0`.
- Routed MoE W4 (`mx4-g32`): **`cos_vs_quant >= 0.9999`**, `nan = 0`.
- **Coherence**: Strix Halo `host_only` BOs are NOT cache-snooped for cached writes (`cos ≈ 0`). Either use official `bo.sync(to_dev/from_dev)` OR verify **100% `_mm512_stream_si512` + `_mm_sfence()` NT-store** writes + **pre-run `bo.sync(from_dev)`** invalidation (details in [references/iron-dataflow-and-host-overlap.md](./references/iron-dataflow-and-host-overlap.md)).

### Step 5 — Measure Real Silicon & Run the Mandatory Simulator Re-Calibration Gate
Compare real-silicon deltas against `xdna2-pipe-sim`:
- **If `|Sim - Silicon| <= 3%` and TPS improved**: Bank the optimization, log it, and move to the next bottleneck!
- **If the simulator predicted a win BUT silicon didn't improve (or diverged `> 3%`)**:
  1. **STOP optimizing blindly!**
  2. Diagnose the missing physical law via `EventTime`/`EventPC`, `llvm-objdump`, `mlir_parser.py`, or SMU/GPU telemetry.
  3. **RE-CALIBRATE `xdna2-pipe-sim`** using unified physical laws (ZERO per-op fudge factors!) until bucket MAPE `< 3.0%` and E2E error `< 1.0%` (see [references/simulator-calibration-and-verification.md](./references/simulator-calibration-and-verification.md)).
  4. Re-rank bottlenecks and resume the loop.
- **Ruthlessly prune losers**: Revert any candidate that regresses on silicon immediately.

### Step 6 — Exact-DAG Host Glue & Two-Half Overlap Hygiene (Full E2E)
Never offload GEMMs/MoE to CPU or GPU. Consult [references/iron-dataflow-and-host-overlap.md](./references/iron-dataflow-and-host-overlap.md):
- Set `OMP_NUM_THREADS=16 OMP_PROC_BIND=close OMP_PLACES=cores GOMP_SPINCOUNT=10000` **BEFORE** `import numpy` / `ctypes.CDLL`; NEVER call `omp_set_num_threads(...)` per layer; NEVER mix `ThreadPoolExecutor` with OpenMP.
- Use single-main-thread async `pyxrt.run.start()` + Two-Half double-buffered `P=1` MoE & `P=40` Post-MoE HC overlap with L3-tiled NT-store gather & 4-YMM native BFP16 scatter-reduce.

### Step 7 — Teardown, Visually Verified Charts & Push
- Release XRT objects (`del runs, kernels, act_bos, w_banks, ctx, elf, dev`) and verify clean `xrt-smi examine -r aie-partitions`.
- Render trajectory, waterfall, and calibrated parity charts with `/usr/bin/python3` and visually inspect EVERY PNG via `read_file` for zero overlap/clipping.
- Update `xdna2-pipe-sim/README.md` + `/xdna-opt` references with any newly discovered hardware laws, clean `/tmp/*` scratch files, and commit/push.
