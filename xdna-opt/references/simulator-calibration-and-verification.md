# `xdna2-pipe-sim` Calibration, Hardware Profiling & Verification Manual

How to keep the real-ELF microarchitectural simulator locked within **`< 3.0%` per-bucket MAPE** and **`< 1.0%` E2E error** (ZERO per-op fudge factors!) across every optimization wave, plus mandatory accuracy & telemetry gates.

---

## 1. Mandatory Clean-Environment & Telemetry Checks (Before Every Measurement!)

Strix Halo shares **one unified LPDDR5X fabric** and **one shared APU PPT governor** across CPU, GPU (`gfx1151`), and NPU (`AIE2P`). A background GPU job pulling `45–50 W` steals LPDDR5X bandwidth and adds `+40 to +170 ms` of false regression even when `gfx_act_pct` inside your own process is `0%`!

Always verify BEFORE benchmarking:
```bash
# 1. Confirm 0 hanging NPU hw contexts
/opt/xilinx/xrt/bin/xrt-smi examine -r aie-partitions

# 2. Check competing host GPU load & idle APU PPT power (expect gpu=0, PPT < 20 W idle!)
echo "gpu=$(cat /sys/class/drm/card*/device/gpu_busy_percent 2>/dev/null)%"
sensors 2>/dev/null | grep -E "PPT:|Tctl:"
```
Inside every benchmark, wrap the continuous wall-clock loop with `R.SmuMonitor(period=0.02)` and log:
- `npuclk_mhz` (must sustain `1805–1810 MHz` DPM7; `< 1750 MHz` indicates PPT throttling!)
- `fclk_mhz` (must sustain `2000 MHz`)
- `socket_w` (expect `55–70 W` for Pure-NPU 20K E2E; `> 85 W` signals OpenMP 32T spin-burn or competing GPU job!)
- `gfx_act_pct` (`<= 1.0%` = `0% GPU` idle floor)

---

## 2. Simulator Calibration Laws (`xdna2-pipe-sim/qwen4_v15_emulator.py`)

### Unified Strix Halo Physical Parameters (ZERO Per-Op Fudge Factors!)
| Parameter | Calibrated Value | Physical Source |
|---|---:|---|
| `f_core_ghz` | **`1.810 GHz`** | Sustained DPM7 clock via `SmuMonitor` |
| `ddr_read_gbs` / `ddr_write_gbs` / `ddr_rw_sum_gbs` | **`55.3` / `46.0` / `78.0 GB/s`** | LPDDR5X convex hull (`alpha_rw=0.418, alpha_wr=0.180`) matches `gdn_wy` `SKIP_MAC` floor (`7.637 ms` vs `7.716 ms`, `1.0%`!) |
| `mall_size_mb` / `mall_read_gbs` | **`32.0 MiB` / `150.0 GB/s`** | Working sets `< 32 MiB` (e.g. QSA V11/V12 2-KV-head `23.67 MB` BO) stay MALL-resident! |
| `stream_bpc` / `lat_cascade_hop_cyc` | **`8.0 B/cyc` / `4.0 cyc`** | AXI4-Stream 64-bit (proven by `W8DBG=skip`: `8,448/8+42.7=1,098.7c`) / 512-bit horizontal cascade |
| `dual_load_same_bank_cyc` / `cross_bank_cyc` | **`1.00` / `0.25 cyc`** | Exact ELF `nm -n` `4 × 16 KiB` L1 bank overlap (`p_same_bank = dot(fa, fb)`); `0.0` cross-bank for 256-bit `vldb.unpack` |
| `t_launch_us(pdi_kb)` | **`105.0 + 107.0 + 1.680 × pdi_kb` µs** | Merged-ELF XRT dispatch + uC handshake + `595 MB/s` config-bus PDI DMA |
| `cpu_npu_shared_ddr_gbs` | **`108.0 GB/s`** | Concurrent 16-core pinned Zen 5 AVX-512 + 8-Shim XDNA2 NPU shared LPDDR5X ceiling (matches all 3 overlap stages!) |
| `cpu_gather_gbs` / `cpu_scatter_gbs` | **`105.0` / `60.0 GB/s`** | L3-tiled NT-store gather (only NT-write bytes hit DRAM!) / 4-YMM BFP16 scatter-reduce |

### Real-ELF Disassembly Pitfalls to Watch During Simulator Calibration
1. **Exact Trampoline-Loop CFG Parsing (V15 Fix for Rolled ASM!)**:
   - In rolled ASM (`w8_mac`, `moe_w4_mac`, `moe_w4_mac_t`, `fa_hex_noncausal_asm`), `jnz r22, #tramp` executes `[prolog] + N * [body] + (N-1) * [trampoline] + [epilog]` (NOT `N * (all_bundles - 24)`!). Using exact CFG slicing directly captures `moe_w4_mac_t`'s peeled 4-stage rotating SwiGLU (`II=20`, `zloop=(80, 4)`) and avoids `+106 cyc/NW` trampoline double-counting!
2. **ELF Symbol-Table L1 `4 × 16 KiB` Bank Overlap Extraction**:
   - Parse `0x70000..0x7ffff` buffer ranges directly via `nm -n` on each compiled ELF to compute `p_same_bank(a1, w1)` / `p_same_bank(kv1, q1)`. Explains from pure L1 geometry why `moe_dn c3` (`a1` & `w1` share Banks 0 & 1) and `qsa_fa c0` (`kv1` & `q1` share Bank 2) incur same-bank stalls while `moe_gu c7` (`LDA ∩ LDB = ∅` in SwiGLU!) is near-collision-free.
3. **Async `start_k()` PDI Overlap & L3-Tiled Gather DRAM Accounting**:
   - Because `pyxrt.run.start()` is asynchronous, PDI config-bus DMA runs concurrently with CPU AVX-512 — never add `+ pdi_oh_ms` on top of `shared_ddr_ms`. Only the `188.7 MB` NT-store writes hit LPDDR5X during gather (`23.6 MB` source stays in Zen 5 L3).

### Mandatory Re-Calibration Loop
Whenever `|Sim - Silicon| > 3%` on any major bucket:
1. **HALT optimization** — do NOT trust rankings from a miscalibrated simulator.
2. Inspect `EventTime` / `EventPC` (`hw_trace_runner.py`), `llvm-objdump` ZLOOPs/spills, `nm -n` L1 bank maps, `mlir_parser.py` switchbox/BD/lock topology, or SMU telemetry to find the missing physical mechanism.
3. Update the unified physical model (NEVER per-op magic constants!), re-run `qwen4_v15_emulator.py`, and confirm **`< 3.0%` bucket MAPE** and **`< 1.0%` E2E error** before picking the next optimization target!

---

## 3. Proven Qwen4-35B-A3B `L = 20,480` Silicon vs Simulator Reference (`V15`, 0% GPU)

Source: [`qwen4_v15_20k_calibrated.json`](file:///home/chihmin/src/xdna2-pipe-sim/results/qwen4_v15_20k_calibrated.json) (`qwen4_v15_emulator.py` run time: `692 ms`):

| Full-E2E Bucket (40 Layers, `L = 20,480`) | V9 Silicon | V14 Silicon | **V15 Silicon** | **V15 Real-ELF Sim** | Sim Err | Primary Roof |
|---|---:|---:|---:|---:|---:|---|
| `qsa_fa` (10L, V12 Fused `fa_hex_noncausal_asm`, MALL KV) | `3,345.3 ms` | `1,388.3 ms` | **`1,158.9 ms`** | `1,158.8 ms` | **`-0.0%`** | `R4_CORE_VLIW_HEX_ASM` |
| `hc_fused` (40× P80 + 40× 2×P40 Shared-L1) | `2,872.0 ms`* | `899.2 ms` | **`894.6 ms`** | `881.2 ms` | `-1.5%` | `R1_DDR_DUPLEX_HC` |
| `moe_gu` (40× 2×P1 `II=20` SwiGLU + gather H1) | `1,741.2 ms` | `885.7 ms` | **`806.4 ms`** | `802.0 ms` | `-0.5%` | `R4_TAIL_SWIGLU_VLIW` |
| `gdn_qkv` (30L, `fill@4` P=80) | `1,350.0 ms`** | `733.1 ms` | **`716.8 ms`** | `715.9 ms` | **`-0.1%`** | `R4_CORE_VLIW` |
| `moe_dn` (40× 2×P1 + scatter H0) | `907.6 ms` | `500.5 ms` | **`497.3 ms`** | `499.3 ms` | `+0.4%` | `R1_DDR_SHIM` + Overlap |
| `attn_ssm_out1` (40L, `fill@4` P=80) | `580.0 ms` | `338.0 ms` | **`331.9 ms`** | `327.5 ms` | `-1.3%` | `R4_CORE_VLIW` |
| `gdn_wy` (30L, V15 Fully-Fused ASM, `98.5%` DDR) | `466.4 ms` | `267.4 ms` | **`263.3 ms`** | `266.3 ms` | `+1.1%` | `R1_DDR_ASYM_DUPLEX` |
| `qsa_qkv` (10L, `fill@4` P=80) | *(in gdn_qkv)** | `194.1 ms` | **`189.7 ms`** | `189.5 ms` | **`-0.1%`** | `R4_CORE_VLIW` |
| `conv1d_k4_bfp` (30L, Direct BFP16) | `311.9 ms` | `160.3 ms` | **`158.6 ms`** | `160.8 ms` | `+1.4%` | `R1_DDR_DUPLEX` |
| `hc_down_red` (40× P80 + 40× 2×P40 `V64b`) | *(in hc_fused)* | `129.3 ms` | **`128.4 ms`** | `126.1 ms` | `-1.8%` | `R1_DDR_READ` |
| `shexp_rtr_gu` (40L, `fill@4` P=80) | `224.6 ms` | `119.6 ms` | **`116.9 ms`** | `114.9 ms` | `-1.7%` | `R4_CORE_VLIW` |
| `glue_gather_ovl` (40× swiglu+shexp_dn ∥ H0) | `859.5 ms`*** | `125.9 ms` | **`110.2 ms`** | `109.6 ms` | `-0.5%` | Shared DDR Overlap (`108 GB/s`) |
| **TOTAL Full-E2E (40L, 20,480 tok)** | `12,661.7 ms` (`1,617.5 tok/s`) | `5,742.1 ms` (`3,566.7 tok/s`) | **`5,373.7 ms` (`3,811.2 tok/s`)** | **`5,351.9 ms` (`3,826.7 tok/s`)** | **`-0.40%`** | **Bucket MAPE = `0.87%`** |
| **TOTAL All-Compute (13 Ops, 20,480 tok)** | `12,068.4 ms` (`1,697.0 tok/s`) | `5,579.3 ms` (`3,670.7 tok/s`) | **`5,215.0 ms` (`3,927.1 tok/s`)** | **`5,198.0 ms` (`3,940.0 tok/s`)** | **`-0.33%`** | **Bucket MAPE = `1.25%`** |

*\*V9 `dense_hc (1,266.8) + npu_resid_rms (1,605.2)`. \*\*V9 `dense_qkv` combined GDN+QSA QKV. \*\*\*V9 `glue_pack_ovl (331.3) + glue_moe_scat (299.0) + bo_sync (229.2)`.*

---

## 4. Mandatory Numerical Accuracy & Honest Benchmark Gates

1. **Standalone FP32 Accuracy Gate** (BEFORE merging any new/edited kernel into the full ELF):
   - Dense W8 / HC Fused / HC Reduce / Conv1d / SwiGLU / Scatter-Reduce: **`cos >= 0.9997`**, `nan = 0`, `inf = 0`.
   - Causal QSA FlashAttention (`L >= 512`): **`min_cos >= 0.999`** across ALL 16 Q heads (including causal diagonal & final block).
   - Chunked-WY GDN (`T = 512` exact per-token recurrence): **`min_cos >= 0.9995`** across checked heads, `nan = 0`.
   - Routed MoE W4 (`mx4-g32`): **`cos_vs_quant >= 0.9999`**, `nan = 0`.
2. **Honest Benchmark Hygiene**:
   - Always use **cold 8-bank DRAM weight BOs** (cycling `w_banks[op][l % 8]`) and **10 independent cold QSA KV BOs** (`qsa_kv_bos[l // 4]`).
   - Run **at least 2 consecutive continuous passes** (`--runs2`) after clock-ramp warmup and confirm BOTH passes hit target TPS with `gfx_act_pct <= 1.0%` and `npuclk >= 1800 MHz`.
   - Always release XRT objects cleanly (`del runs, kernels, act_bos, w_banks, ctx, elf, dev`) and confirm clean `xrt-smi examine -r aie-partitions`.


---

## 5. Live `llama-server` V16 21K Calibration & Accuracy Reference (`qwen4_v16_llama_emulator.py`)

Source: [`qwen4_v16_llama_21k_calibrated.json`](file:///home/chihmin/src/xdna2-pipe-sim/results/qwen4_v16_llama_21k_calibrated.json) (30 active ELFs out of 60 merged in `qwen4_llama_prefill_v16.elf`, `1.5 s` runtime, ZERO fudge factors):

| Live `llama-server` V16 Subsystem (`L = 21,154`, 40L, `0% GPU`) | Pass 2 HW | Pass 4B HW | **Pass 4D Final HW** | **V16 Real-ELF Sim** | Sim Err | Primary Mechanism / Roof |
|---|---:|---:|---:|---:|---:|---|
| `hc` (80× `hc_prep`+`dn`+`mid`+`up`+`post`, FP16 `res_hc`) | `3,004.6 ms` | `2,595.4 ms` | **`2,460.0 ms`** | `2,477.8 ms` | `+0.7%` | Split-NT/`clflushopt` + 198 MB W→R turnaround |
| `qsa_fa` (10× pack + V14.1 `qsa_fa_h224` masked ASM) | `1,916.7 ms` | `1,733.0 ms` | **`1,383.2 ms`** | `1,392.1 ms` | `+0.6%` | `R4_CORE_VLIW_V141_ASM` (`k_eff = 1.80` sync) |
| `moe_gu` (40L, 417 dispatches across 10-tier dynamic ELFs) | `1,455.5 ms` | `1,491.6 ms` | **`1,343.1 ms`** | `1,308.8 ms` | `-2.6%` | `R4_TAIL_SWIGLU_VLIW` ∥ 16T gather |
| `moe_dn` (40L, 10-tier ELFs ∥ Arch-Z pure-NT BF16) | `1,492.9 ms` | `1,538.3 ms` | **`1,014.1 ms`** | `1,012.2 ms` | **`-0.2%`** | Shared 108 GB/s DDR ∥ Arch-Z BF16 |
| `gdn_qkv` (30× `w8_gdn_qkv_p84` + 16T `invalidate`) | `789.4 ms` | `788.0 ms` | **`796.3 ms`** | `791.6 ms` | `-0.6%` | `R4_CORE_VLIW` + 170 GB/s inv |
| `shexp+rtr` (40× ShExp W8 ∥ router + bucket-0 prep) | `737.4 ms` | `535.7 ms` | **`499.5 ms`** | `498.8 ms` | **`-0.1%`** | `R4_CORE_VLIW` + router overlap |
| `gdn_out` (30× norm+pack + `w8_out2k_p84` + S_final SDMA) | `509.4 ms` | `488.2 ms` | **`477.7 ms`** | `475.1 ms` | `-0.5%` | `R4_CORE_VLIW` + host gated norm |
| `qsa_idx` (10× RoPE + SDMA KV + AVX-512 FP16 indexer) | `996.1 ms` | `829.1 ms` | **`386.3 ms`** | `385.8 ms` | **`-0.1%`** | Zen 5 AVX-512 FP16 + coalesced SDMA |
| `gdn_wy` (30× `gdn_wy_c1344` stateful single-loop) | `355.6 ms` | `353.8 ms` | **`365.0 ms`** | `370.0 ms` | `+1.4%` | `R4_CORE_VLIW_WY` (`gdn_wy_step` wrapper) |
| `gdn_prep` (30× conv1d + SiLU + L2norm + `QKi`/`VBi` pack) | `317.2 ms` | `280.6 ms` | **`248.0 ms`** | `243.7 ms` | `-1.7%` | Split-NT/`clflushopt` pack |
| `qsa_unp+glue` (`qsa_fa_unp` 51.4 ms + 40L dispatch glue) | `297.2 ms` | `297.6 ms` | **`162.2 ms`** | `162.4 ms` | **`+0.1%`** | Host unpack + barrier glue |
| `emb+ple` (Emb + 8T `madvise` PLE + 2× W8 NPU + post) | `1,565.1 ms` | `532.1 ms` | **`96.3 ms`** | `97.2 ms` | `+0.9%` | 8T `madvise` mmap prefetch (`16.3×`!) |
| `qsa_out` (10× `w8_out2k_p84` + 16T `invalidate`) | `91.2 ms` | `91.1 ms` | **`92.8 ms`** | `91.4 ms` | `-1.5%` | `R4_CORE_VLIW` + 170 GB/s inv |
| `comb+head` (Layer-39 FP32 flush + `hc_head` + `h_nextn`) | `44.6 ms` | `47.6 ms` | **`53.7 ms`** | `54.8 ms` | `+2.0%` | L39 direct FP32 flush + SDMA |
| **Internal Trunk Total (40L, `21,154` tok)** | `13,697.2 ms` (`1,544 t/s`) | `11,471.3 ms` (`1,844 t/s`) | **`9,378.2 ms` (`2,255.6 t/s`)** | **`9,361.6 ms`** | **`-0.18%`** | **14-Bucket MAPE = `0.95%`** |
| **Live HTTP E2E Total (incl. `blk.40` MTP-3 Pre)** | — | `11,982.1 ms` (`1,766 t/s`) | **`10,040.3 ms` (`2,107.7 t/s`)** | **`10,023.6 ms` (`2,111 t/s`)** | **`-0.17%`** | **`1.80×` vs V15 Single-Op (`1,173 t/s`)** |

### Live `llama-server` Accuracy & Deployment Verification Gates
1. **WikiText2 Perplexity Gates** (ALWAYS use default `f16` KV — do NOT pass `-ctk q8_0 -ctv q8_0`!):
   ```bash
   LLAMA_XDNA_FULL_PREFILL=1 LLAMA_XDNA_PREFILL=0 llama-perplexity \
     -m <UD-Q4_K_M> -f wikitext2_test.txt -c 8192 -b 8192 -ub 512 --chunks 1 -ngl 99 -fa on  # Gate: <= 7.90 (Pass 4D: 7.8646)
   LLAMA_XDNA_FULL_PREFILL=1 LLAMA_XDNA_PREFILL=0 llama-perplexity \
     -m <UD-Q4_K_M> -f wikitext2_test.txt -c 512  -b 512  -ub 512 --chunks 8 -ngl 99 -fa on  # Gate: <= 7.55 (Pass 4D: 7.5120)
   ```
2. **Production Service Gates (`:8014` `qwen4-35b-npu-gpu.service`)**:
   - `BATCH=24576`, `UBATCH=512`, `LLAMA_XDNA_FULL_PREFILL=1`, `LLAMA_XDNA_PREFILL=0`, `LLAMA_XDNA_FULL_PROFILE=0`.
   - Confirm `gfx_act_med <= 1.0%` during 4K & 21K Prefill, `>= 100 tok/s` coherent 21K Warm-KV GPU MTP-3 Decode, and `MemAvailable >= 10 GiB` when co-resident with `:8011`.

## 6. Live MoE Per-Bucket Model & the V16 -> V17 MoE Gap (`qwen4_moe_live_model.py`, 2026-12-11)

**Lesson: before blaming routing skew for a live-vs-standalone gap, trace every launch.** Live V16 MoE took `2,346 ms` per 21K prefill vs `1,301 ms` standalone. Forcing balanced routing (`LLAMA_XDNA_MOE_ROUTE=uniform`) in the same server was slower (`2,406 ms`). The standalone number assumes exactly 320 tokens per expert per half, which gives 160 full launches and no padding. The real causes:

| Term (21K, 40 layers) | V15 standalone | V16 live | V17 live (default) |
|---|---:|---:|---:|
| Useful token compute | 1,107 | 1,144 | 1,144 |
| Padding (empty token slots) | 0 | 323 | 221 |
| Launch fixed cost (GU `0.576` + DN `0.548` ms per bucket) + weight-stream floor | 167 | 548 | 452 |
| GU/DN output invalidates | 0 | 153 | 138 |
| Exposed host steps (Phase B unpack + repack + W_dn copy) | 0 | 159 | 151 |
| **Measured MoE phases** | **1,301** | **2,346** | **2,098** |

The **NPU launch law** fitted on live traces (no per-tier factors) is `t = fixed + NC x max(cap x t_tok + t_exp, t_w + a x cap x t_tok)`:
- GU: `t_tok` 0.1142 us, `t_w` 18.9 us, `a` 0.38.
- DN: `t_tok` 0.0548 us, `t_w` 9.4 us, `a` 0.43, `t_exp` 3.75 us.

It is checked out of sample on the V15 NC=256 kernels (`-1.0..-3.9%`). Two consequences:
- Back-to-back launches of the same kernel still pay the full fixed cost: 4 consecutive `b64p2` launches match the model to `0.3%`.
- Overlap contention: CPU host steps `x1.04`, NPU DN `x1.03`, GU `x1.00`, because GU is MAC-bound and does not slow down under CPU DDR traffic.

**V17 host-only fix** (`LLAMA_XDNA_MOE_SCHED=1`, `LLAMA_XDNA_MOE_PLAN=3`, now the defaults):
- Repack GU->DN in Phase A slack.
- Split experts into full X-token chunks and run a DP over the existing 10 tiers with the cost law above.
- Order launches so that the cheapest bucket goes first. `prep_gu(0)` is exposed behind the 1.675 ms `w8_shexp_dn`; the DP order put a 3 ms `b64p2` prep there, which cost up to ~60 ms.

Measured in one server window, 3 passes per config in a Latin square:
- HTTP 21K: `10,078 -> 9,775 ms` (`2,100 -> 2,166 tok/s`).
- Launches: `416 -> 293`.
- The `moe_y_flat` sampled hash was identical in every pass.

**Model accuracy:** MoE MAPE `0.90%` over 18 live passes.
- Discard the first 21K pass of a window as a measurement; it includes BO allocation.
- Validate a scheduling change by the **predicted change vs the measured change in the same window**: the trunk moves 1-4% between windows (background load).
- HTTP SD per config is `110-250 ms`, so use >= 3 passes per config.

Next items are model estimates that need new kernels (not measured):
- Ragged kernels that skip padded rows: `~-110 ms`.
- Adding NC 128/256 tiers and one fused GU+DN launch per bucket: MoE to `~1,840 ms`.

**Safety:** on 2026-12-11 an NPU engine init (`~17 GB` into `host_only` BOs) next to a busy `:8011` hit a data fabric sync-flood reset of the whole machine. Gate the first prefill and every request on `:8011 /slots` idle, keep one engine init per window, guard MemAvailable, and check `journalctl -k -b 0 | grep -c "Hardware Error"` after each window.

## 7. Live Roofline With the Unavoidable Overheads (`qwen4_live_roofline.py`, 2026-12-11)

**Lesson: a standalone kernel benchmark is not the ceiling of the live server.** The V15 standalone `3,811 tok/s` ran with synthetic uniform routing and left out work that only the live server does: the MTP drafter layer, embedding + PLE, the head and the QSA indexer. Price the whole live prefill under one target design and report tiers:

| Tier (21,162 tokens, every op on the NPU incl. the drafter layer) | Prefill | tok/s |
|---|---:|---:|
| T0 physics floor: each kernel at max(MAC peak, DDR roof) on essential bytes | `3,849 ms` | `5,498` |
| T1 = T0 + unavoidable overheads | `4,487 ms` | `4,716` |
| **T2 = best demonstrated kernels on this silicon + unavoidable** (realistic target) | **`6,023 ms`** | **`3,513`** |
| Old roofline (V15 standalone, scaled) | `5,553 ms` | `3,811` |
| T3 live V17 measured | `9,775 ms` | `2,165` |
| T3 live V18 measured (section 8) | `9,224 ms` | `2,294` |

Count an overhead as unavoidable only if the host must do it or the array needs it. Price each one with a measured law:
- **Runs:** each run costs `55 us` XRT + `107 us` + `1.68 us/KB` PDI + `80 us` completion. This matches the fitted MoE launch cost within `6 us`. The big kernels fill the 16 KiB program memory, so every op switch reloads it.
- **MoE padding:** pad to the 32-row tile per expert. This is 2.3% with real routing.
- **Gather (routing + token rows into expert order):** the shim DMA has no index lists. Hide it behind `swiglu` + `shexp_dn` and the GU runs.
- **Combine (DN rows back to token order + 8-way sum):** the host does it at `60 GB/s` on 2,880 B per routed row (V15 rate). Pipeline it with the next HC in token chunks. The extra runs of that chunking are part of the cost.
- **Host token lookups:** embedding + PLE.
- **Overlap rule:** CPU and NPU share `109 GB/s` (measured in section 8; it was a `108 GB/s` estimate), so `T = max(T_npu, T_cpu, (B_npu + B_cpu) / 109 GB/s)`.

The unavoidable cost at T2 is `581 ms`; at T1 it is larger (`641 ms`) because faster kernels hide less host work. Two checks:
- With V15's own two-half schedule the MoE boundary model gives `140 ms` against `158.6 ms` measured (`-11.8%`).
- Every subsystem must satisfy T2 <= measured.

Remaining gaps:
- **Integration gap** (T3 - T2 = `3,749 ms`, avoidable with today's kernels), ranked: HC `1,263`, MoE `789`, GDN `455`, QSA `394`, MTP drafter on GPU `324`, router/shared expert on CPU `276`, glue `110` ms.
- **Kernel headroom** (T2 - T1 = `1,536 ms`, needs better kernels): QSA FA `588` (57.6% VMAC), MoE `373`, GDN `359` ms (`gdn_wy` moves about twice its essential bytes).

**Honesty note:** the MTP drafter catch-up (`blk.40` over the whole prompt in `common/speculative.cpp`) runs on the GPU, about `0.55 s` of a 21K prompt. A `gfx_act` median of `1%` hides it, so "0% GPU" holds for the 40-layer trunk only.

## 8. Pipelined Live HC Step + Measured Shared DDR (V18, 2026-12-11)

**Lesson: a CPU step and an NPU step on different token chunks can run at the same time.** The live HC step was serial: CPU prep -> NPU `w8_hc_down` -> CPU mid -> NPU `w8_hc_up` -> CPU post, all tokens each time, so one side always waited. Cut the tokens into 3 chunks of 32 passes on the P = 32 kernels and run the CPU steps of one chunk while the NPU runs another (one NPU run in flight). The rows are independent, so the result is bit-exact. Also keep the staged MoE DN rows in BFP16 (2,304 B/row) instead of BF16 (4,096 B/row): BFP16 -> BF16 is exact.

A/B on one live server, 4 arms interleaved, 5 x 21K each, quiet-machine gate:

| Arm | HTTP prefill | trunk | HC | MoE |
|---|---:|---:|---:|---:|
| serial (V17) | `9,854 ms` | `9,284` | `2,660` | `2,096` |
| BFP16 rows | `9,701` | `9,135` | `2,557` | `2,080` |
| HC pipeline | `9,283` | `8,714` | `2,116` | `2,095` |
| **both (V18)** | **`9,224 ms`** | **`8,655`** | **`2,085`** | **`2,078`** |

Laws found (all in `xdna2-pipe-sim`):
- **Shared DDR is now measured:** fit `S` in `share = min(1, max(S, d_npu, d_cpu) / (d_npu + d_cpu))` on the pipeline arm: `109 GB/s` (a second window gave `114`). Out-of-sample check on the pipeline + BFP16 arm: `+0.9%`. Per step the split is off by about 10% (post slows more than its bandwidth share says, prep less).
- **Decode cost eats part of a byte saving:** the 8-row MoE combine read runs at `106.3 GB/s` on BF16 rows (DDR bound) but `88.3 GB/s` on BFP16 rows (decode bound, 16 threads, microbenchmark). The saving is `2.1 ms` per combine, not the `2.9 ms` the bytes suggest.
- **MoE unpack:** only `11%` of the per-row unpack cost scales with the staged-row size; the rest is reading the DN output.
- **Fit host steps on the real profile, not on traffic guesses:** a fixed + per-token law per step from two prompt sizes. The older traffic laws put the res_hc read-modify-write in the wrong step and were 7% low.
- The `+1.55 ms` W->R turnaround of `hc_down` (V16 law) is not in the V17 no-stall runs. About 1 run in 5 has a `+125..145 ms` stall instead (serial: inside the `hc_down` wait; pipeline: outside the timed steps). Not modeled yet.
- Emulator vs the no-stall runs of all four arms: trunk `+0.4..+0.9%`, HC `-0.3..+0.8%`, MoE `+0.5%`.

Measurement hygiene learned here:
- **`gpu_busy_percent` can read 100% on an idle GPU** when a compute queue waits on a signal (GRBM shows the graphics pipe and CP compute busy, shader units idle). Gate on real shader work: `max(SPI, Texture Pipe)` from `amdgpu_top -J -n 1 -s 300`.
- **One engine init per window:** switch the mode per request with a small control file read at the start of each call, so all arms share one server and one weight load, interleaved.
- **Bit-exact check per call:** hash the trunk output (64 B at a rotating offset of every row). A logits hash is useless when the call has no output rows.
- Gate each window: production engine idle, other GPU apps paused (check their queue first, always restart them), MemAvailable guard, and the `Hardware Error` count in the kernel log before and after.

Roofline after V18: T2 `6,023 ms` (unchanged target), T3 `9,224 ms`; integration gap `3,200 ms` (HC `863`, MoE `726`). **Correction:** most of this gap needs new or fused NPU kernels, not only host changes. The V15 `hc_fused` kernel computes a different HC (it cannot be dropped in), and two V17 fused HC kernels measured 1.75x slower than the split path.


---

## V18 hc_upgm calibration recipe (12-12)

- Calibrate on the **sequential** arm (every step runs alone, so each bucket is one law): CPU step times of that window,
  derive bandwidth (`105.7 GB/s`), and the live NPU extra over the standalone array law (`+0.15 / +0.33 ms` per 84
  passes for `w8_hc_down2` / `hc_upgm`). Validate on the **pipelined** arm out of sample.
- The live extra scales with passes (data), not with launches: per-pass `+1.5%` vs per-launch `+3.1%` on the
  3-chunk pipeline (`qwen4_hc_upgm_model.py`, `EXTRA_MODE`).
- Compare the model's makespan with the measured HC total, not with the sum of the measured buckets (the HC total
  holds ~28 ms of unattributed time per 21K prefill).

## 9. Glue placement physics, PLE page faults, w14 calibration (12-12)

- **Standalone NPU glue loses to the CPU unless it cuts bytes.** A glue kernel on the NPU moves the same bytes at the
  NPU DDR hull `t = max(R/55.3, W/46, (R+W)/78)` plus `~0.5 ms` per launch; Zen 5 streams `~96 GB/s`. Qwen4 21K:
  HC prep `1,103 ms` CPU vs `1,226 ms` NPU standalone (slower); GDN prep `314` vs `241` (`165` with a BFP16 hand-off
  to `gdn_wy`); gated RMSNorm `241` vs `203` (`162` fused). Rank "move to the NPU" steps by fused bytes, not by CPU time.
- **CPU work hidden behind an NPU kernel is not on the critical path.** The QSA indexer (`25.6 ms`/layer) overlaps
  `w8_qsa_q` (`~17 ms`): an NPU indexer saves only the exposed `~8.6 ms`/layer minus its own NPU time.
- **Look for host buffers filled per call and never read.** `set_input_kpool` filled a `224 MB` F16 pool mask
  (one thread) + vector copy on every call although the NPU FA path never reads it: `-48 ms` per call.
- **Zero-parameter laws for host refactors.** Fusing Q decode/norm/RoPE into the FA pack: CPU bytes removed from the
  critical path / `96 GB/s` predicted `-100.4 ms`, measured `-104.5 ms`.
- **Page-cache-resident tables are an environment term.** Qwen4 `per_layer_token_embd` is `10.7 GiB` (IQ4_NL hash
  table); a 21K prompt touches `~338 K` pages. With `MemAvailable 8.5-10.7 GB` the gather ran `109-1,680 ms`
  (page-cached `~20 ms`). Book the cached value in the roofline and report the excess apart; check `MemAvailable`
  in every A/B record before trusting `emb+ple`.
- **Stale CPU-stage constants.** `gdn_prep` ran `22 %` slower than in the 12-10 window with unchanged code while
  `hc_prep` matched its 12-12 law: recalibrate CPU-stage laws in the same window as the A/B they explain.
- **agy V17 QSA kernels at 21K** (kvi/q/idx/qm/fa/gate, standalone, MCE 17): `244.9 ms`/layer total vs the live
  `~180 ms`; idx alone `50 ms`/layer (CPU `25.6`). Not usable except as a reference.
