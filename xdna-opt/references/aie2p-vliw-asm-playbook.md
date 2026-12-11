# Peano AIE2P ISA & Hand-Scheduled VLIW ASM Optimization Playbook

Empirical AIE2P (`gfx`/XDNA2 Strix Halo) VLIW scheduling rules, exact pipeline stage latencies, register allocation patterns, and algorithmic matrix-engine tricks proven across **Qwen4-35B-A3B V4 → V14** (`3,670.7 tok/s` compute / `3,566.7 tok/s` full E2E @ `L = 20,480`).

---

## 1. Exact Silicon-Verified AIE2P Pipeline Latencies & Hardware Pinning

### Hardware Load/Store FIFO Register Pinning (Non-Negotiable!)
On AIE2P hardware, the unaligned 512↔576-bit `bfp16ebs8` FIFO instructions are **hardwired to fixed pointer & offset registers** (using any other pointer triggers Peano `invalid operand for instruction`):
- **Load FIFO 0 (`lf0`)**: **ONLY `[p0, lf0, r24]`** (`vlda.fill.512`, `vlda.pop.576`)
- **Load FIFO 1 (`lf1`)**: **ONLY `[p1, lf1, r25]`** (`vldb.fill.512`, `vldb.pop.576`)
- **Store FIFO (`sf`)**: **ONLY `[p2, sf, r26]`** (`vst.push.576`, `vst.push.576.conv.bfp16ebs8.fp32`, `vst.flush.512`, `vst.flush.512.conv`)

> **16-Byte Unaligned `fill` Support**: `vlda/vldb.fill.512 [p, lf, r]` automatically handles 16-byte aligned pointers (e.g., `bufV + nb * 144`, where `144 % 64 ∈ {0, 16, 32, 48}`) — `1 fill + 2 pops` always covers `144 B` cleanly (`16 + 64 + 64 = 144 B`).

### Exact Pipeline Stage Timings (Verified via EventPC + Real-Silicon FP32 Cosine Tests)
| Instruction / Pair | Read Stage | Write Stage | Ready Latency | Proven Hardware Behavior |
|---|---|---|---:|---|
| `vlda.pop.576` / `vldb.pop.576` → `vmac.f` | — | `E7` (`+7`) | **`8 cyc`** | New `pop` into same `ex` reg can safely issue up to 5 cyc before previous user's last read (`T_issue + 7 > T_last_read`)! |
| `vlda.fill.512` → `vldb.pop.576` (same `lf`) | — | — | **`5 cyc`** | **Zero-QEY Law**: Popping the same FIFO `< 5` cycles after a `fill` triggers multi-cycle `MEMORY_STALL`. Always separate `fill` and first `pop` by `>= 6` cycles (or preload `fill` inside previous iteration). |
| `vmul.f` / `vmac.f` (`CONF_BFP=0x30C`) → `vmac.f` | `E1`/`E2` | acc fwd | **`4 cyc`** | Accumulator forwarding supports `4`-cycle stride per `dm` (`vmul.f` works natively for `bfp16ebs8` zero-init!). |
| `vmul.f` / `vmac.f` → `vconv.bfp16ebs8.fp32` / `vst.conv` | `E1` | `E6` (`+6`) | **`6 cyc`** | **WAR Safety**: Next `vmul.f dm_i` at `T` writes `E6` (`T+6`), so `vst.conv dm_i` at `T+3` reads `E1` (`T+3 < T+6`, 100% safe!). **Trap**: `vst.conv cmh3` at `+9` collides with next `vmul.f dm3` writing at `+9` — keep `vst` strictly `< T_next_vmul + 6`! |
| `vconv.bfp16ebs8.fp32 ex, dm` → `vmac.f` / `vst.push.576` | `E1` (`dm`) | `E4` (`+4`) | **`4 cyc`** | Runs in **ST slot**. Allows overlapping `vconv[k+1] ex6` at `tk+29` with `vst.push.576 ex6` at `tk+30` (`29+4=33 > 30`). |
| `vlda` (64B) / `vldb` (64B) → `vmac.f` / `vconv` | — | `E7` (`+7`) | **`7 cyc`** | Same-bank dual load (`vlda + vldb` in same bundle hitting same 16 KiB bank) adds `+1 cyc` `MEMORY_STALL`; cross-bank 512-bit adds `~0.25 cyc`. |
| `vlda bm` (accumulator load) vs `vadd.f dm, dm, dm2` | **`E2`** (`+1`) | **`E5`** (`+5`) | **`t_vlda >= t_vadd`** | **Wave 4 Hazard Law**: `vadd.f` reads `dm2` at `E2` (`t_vadd + 1`) while `vlda bmll2` writes at `E5` (`t_lda + 5`). Issuing `vlda bmll2` at `t_vadd - 4` (`E5 = t_vadd + 1`) silently overwrites rows 0..1 before `vadd.f` reads them! Always issue `vlda bmll2..bmhh2` at `>= t_vadd + 0`. |
| `mov p3, r27` → `vst [p3]` | `E1` | `E2` | **`>= 2 cyc`** | Pointer transfer from scalar reg requires `>= 2` cycles before store issue. |
| `vexp2` (BF16/FP32) | — | — | — | **FTZ Law**: AIE2P hardware `vexp2` natively flushes large negative inputs (`< -126`) to `0.0` — never waste vector cycles on explicit `-120` clamping! |

### Exact `bfp16ebs8` Load/Store FIFO Cadence (`72 B` Blocks, Zero Leftover Bytes)
- **Compact 16-Cycle ZOL Pattern (`r24/r25: 0 → 64 → 0`, Wave 4 `gdn_wy` V15)**:
  - Every 4-`kb` group (`8` pops) = **1 explicit `fill.512`** (`0→64`) + **8 `pop.576`** (`64→56→…→0`, 8 auto-fills) = exact `576 B = 9 × 64 B` with **ZERO OOB reads**, **ZERO extra fills**, and 100% VMAC peak (`II=16`, 2-bank `ex0..ex7`, `lc=3`), saving `-528 B` PM per function AND `-3 cyc/nb`!
- **Reading 32 blocks (`2,304 B = 36 × 64 B`)**:
  - `1` initial `vlda.fill.512` (before `k=0`, `>= 6 cyc` before first pop) + `32` `vlda.pop.576` + **`3` extra `vlda.fill.512`** at `k ∈ {1, 5, 9}` (NOT at `k=13`!).
  - **V15 `fill@4, fill_dist=8, fill_ov=0, ov=5` Schedule**: Placing extra `vlda.fill.512` at cycle `4` (`fill_dist=8` before next pop, zero overlap with `vldb`) eliminates all residual FIFO stalls across Dense W8 & MoE W4 (`-13 cyc/pair`, `-36 ms` on Dense W8).
  - Each `8` pops (`576 B = 9 × 64 B`) consumes `8 × 64` (pop) `+ 1 × 64` (fill). At `k=15` pop #32, FIFO holds **exactly `0` bytes** and pointer advances by **exactly `2,304 B`**!
- **Stack Direction & Sizing Trap**: AIE2P stack grows **UPWARD** (`[sp, -off]`), and `main()` holds a `0x40` frame — always set `stack_size >= SW_STK_BYTES + 0x40`!
- **`aie::transpose(V64b, 8, 8)` Cost**: Compiles to just **2 `vshuffle(0x34/0x35)`** instructions (ultra-cheap!).
- **Writing `bfp16ebs8` (`sf`, `r26`)**:
  - Each `vst.push.576` / `vst.push.576.conv.bfp16ebs8.fp32` writes 64 B and buffers `+8 B` in `sf`.
  - After **8 pushes** (`576 B`), issue **ONE** `vst.flush.512.conv [p2, sf, r26]` (matching `.conv` if the 8th push was `.conv`, else `vst.flush.512`) — NEVER flush after every push (Peano C++ wastes 2 flushes per 2 `kb`, choking the ST slot!).

---

## 2. 100%-VMAC-Peak Modulo Scheduling Patterns

### A. 5-Accumulator (`dm0..dm4`) `II = 6` Scheduling (`gen_gdn_v11_asm.py`: `update_state_bfp_asm`)
When each block needs `6` VMACs (`sh*egh`, `sh*egl`, `sl*egh`, `dt0*k0`, `dt1*k1`, `nh*negI`) + `vconv` + `push_h` + `push_l` + `0.25 flush`:
1. **Find 6 distinct `mod 6` VMAC offsets** satisfying all accumulator (`>= 4 cyc`) and `vmac → vconv → vmac` (`>= 6 + 4 = 10 cyc`) latencies:
   - `{0, 4, 8, 13, 17, 27}` → `mod 6 = {0, 4, 2, 1, 5, 3}` → **100.0% VMAC peak, zero collisions!**
2. **Minimize `ex` live ranges by reordering independent ops**:
   - Compute `sh*egh` (`+0`) and `sh*egl` (`+4`) **back-to-back** so `sh` dies at `+4` instead of `+8`, and delay popping `sl` until `tk - 3` (`-7` reg-cycles saved!).
3. **Exploit `E7` writeback for zero-spill `ex` assignment** (`ex0..ex11` = 12 regs):
   - Constants across outer loop: `ex9, ex10, ex11`; per-`nb`: `ex7, ex8`.
   - Scratch: `sh ∈ (ex0, ex1)`, `sl ∈ (ex2, ex3)`, `k0 = ex4`, `k1 = ex5`, `nh = ex6`.
4. **Keep all 4 ST-slot ops on distinct `mod 6` residues** in strict chronological FIFO order:
   - `vconv` @ `6k + 23` (`mod 6 = 5`), `push_h` @ `6k + 30` (`mod 6 = 0`), `push_l` @ `6k + 33` (`mod 6 = 3`), `flush` (`k ∈ {3,7,11,15}`) @ `6k + 34` (`mod 6 = 4`).
5. **Result**: Cuts Peano's `1,818 cyc` C++ loop down to `~1,140 cyc` (`cos = 0.999615, nan = 0`).

### B. Bank-Disjoint `ST (cmh, cml)` vs `LDA (cml, cmh)` (`gen_hc_down_asm_v14b.py`)
When `y_acc` ping-pong pointers satisfy `p2 = p4 + 512` (`512 % 256 == 0`, same bank mod 8 for matching halves):
- Issue `ST` in **`(cmh, cml)`** order while issuing `LDA` in **`(cml, cmh)`** order!
- All 6 overlapping cycles hit strictly disjoint 8 KiB L1 banks with **0 extra cycles** and **0 bank conflicts**.

### C. Rolled-Loop ASM PDI Size Law (`< 2.5 KB` `.o`)
- Unrolling an outer `NQC`/`RP` loop (`10.2 KB` `.o`) explodes PDI by `+260 KB` (`+440 µs/launch` config-bus tax!).
- Roll outer `RP`-pair loops with ZOL (`movxm ls/le`, `add.nc lc`) + software back-edge (`jnz r22`) so `.o` stays `< 2.5 KB` (~`185 KB` PDI) while sustaining **73–85%+ VMAC efficiency**.

### D. V15 Zero-Bank-Conflict `II=20` 4-Stage Rotating SwiGLU & Stackless `fa_hex_noncausal_asm`
- **4-Stage Rotating SwiGLU (`gen_moe_w4_asm.py`, `moe_gu` `-74.2 ms`)**: Move polynomial constants to `lfl0/lfh0/lfl1/lfh1` and pin `dm4 = c0_f32` permanently so `LDA ∩ LDB = ∅` (0 dual-load conflicts across the entire `zloop=(80, 4)` SwiGLU epilog, cutting `+95 cyc/NW`!).
- **Stackless 3-Pair Register-Resident FlashAttention (`gen_qsa_v12_asm.py`, `qsa_fa` `-238.8 ms`)**: Keep all 3 pairs of `KQ + Softmax + PV` completely inside `dm0..dm4` / `ex0..ex11` with zero `s_buf`/`pa_a`/`pa_b` L1 spills and isolate the `0.9%` causal diagonal slow path into a `noinline` callee so `fa_hex_tile` compiles to a stackless tail-call!

---

## 3. High-Impact Algorithmic & Peano C++ Kernel Tricks

1. **1-Cycle Hardware `bfp16ebs8 → FP32/BF16` Decode via Constant `ID8X8` Matrix**:
   - Define a static constant 8×8 `bfloat16` identity matrix (`0x3f80` on diagonal) converted once to `bfp16ebs8` (`id8x8_bfp`).
   - `mul_8x8_8x8T(x_bfp, id8x8_bfp)` decodes 64 `bfp16ebs8` elements to FP32 `accfloat` in **1 vector cycle** (`cos = 0.9999+`)!
   - Unlocks direct BFP16EBS8-in/out elementwise ops (`conv1d_k4_bfp` `78–79 GB/s` full-duplex, `swiglu_bfp`, zero-copy `hc_down_red`).
2. **Zero-`inv` Vector Chebyshev Minimax `SiLU`/`SwiGLU` & Dual-Interleaved `silu128_vec`**:
   - AIE2P has **NO vector `vinv`/`vinvsqrt`** — `aie::inv(V64b)` expands into 64 scalar `inv` (`~105 cyc`!).
   - Compute `t = exp2(-|x| * log2e) ∈ [0, 1]` using hardware `vexp2`, evaluate degree-4/5 minimax polynomial for `1/(1+t)` in vector FMA (`~15 cyc`, `cos = 0.999992`), and use `x >= 0 ? x*p : x*t*p`.
   - Interleave two `V64b` vectors (`silu128_vec`) to hide all 6-cycle vector pipeline latencies.
   - For `RMSNorm`, reduce `sum_sq` in vector, take **`aie::invsqrt((bfloat16)msq)` on 1 scalar lane** (`1 cyc`), then broadcast!
3. **Matrix-Engine Neumann Series Inversion (`gdn_wy_core_v11.cc`: `invert_16x16_lt`)**:
   - For strictly lower-triangular nilpotent 8×8 matrix `L` (`L^8 == 0`):
     `(I + L)^{-1} = (I - L)(I + L^2)(I + L^4)` — **EXACT** in 3 matrix-engine doublings (`8` hardware `bfp16ebs8` VMACs), plus Schur complement `T10 = -T11 @ L10 @ T00` (`2` VMACs)!
   - Replaces a 693-cycle scalar nested loop with **`~110` cycles** (`-580 cyc/chunk` saved!).
4. **`V64f` (4-reg, 2048-bit) Stack-Spill Trap (`hc_down_red_core_v14.cc`)**:
   - Keeping 6 `V64f` values live in a tail reduction kernel forces `88` stack spills (`764` bundles, `2,368 B` stack, `1.37 ms`).
   - Switching scaling/multiply to `V64b` (1-reg, 1024-bit) cuts spills `88 → 12`, bundles `764 → 338`, `stack_size=0x400`, reaching **`58.2 GB/s` Read** (`97%` of Read peak, `cos_fp32 = 0.99988`)!
5. **Caller-Saved Register Discipline in Hand-Written ASM**:
   - Stick strictly to verified caller-saved registers: `r0..r7`, `r24..r26`, `m0..m3`, `p0..p5`, `ex0..ex11`, `dm0..dm4` (zero prologue/epilogue stack spills!).

---

## 4. Mandatory Post-Compile ELF/ISA Audit Commands

Run immediately after EVERY Peano compile BEFORE touching silicon:

```bash
# 1. Per-function bundle & stack-spill audit
PEANO=$(python3 -c 'import sys; sys.path.insert(0,"/home/chihmin/src/qwen4-npu-prefill"); import repack as R; print(R.PEANO)')
"$PEANO/bin/llvm-objdump" -d path/to/elfs_op_core_0_2.elf | python3 -c '
import sys, re
fn, cnt, sp = None, {}, {}
for ln in sys.stdin:
    m = re.match(r"^[0-9a-f]+ <([^>]+)>:", ln)
    if m and not m.group(1).startswith(".L"):
        fn = m.group(1); cnt[fn] = sp[fn] = 0
    elif fn and re.match(r"^\s+[0-9a-f]+:", ln):
        cnt[fn] += 1; sp[fn] += ("[sp," in ln)
for k, v in sorted(cnt.items(), key=lambda x: -x[1])[:15]:
    print(f"{k:50s} bundles={v:4d} spills={sp[k]}")'

# 2. Check for scalar inv / invsqrt / out-of-line jl traps
"$PEANO/bin/llvm-objdump" -d path/to/elfs_op_core_0_2.elf | grep -E "inv|__mulsf3|__divsf3|jl\t" | head -n 30

# 3. Check core PM size (< 16 KiB limit) and L1 data size (< 64 KiB incl. stack)
"$PEANO/bin/llvm-size" path/to/elfs_op_core_0_2.elf
```


---

## 5. V14.1 Bitwise-Masked QSA FlashAttention ASM & AIE2P `ex`↔`x` Register Aliasing Law

1. **AIE2P Register Aliasing Trap (`ex0..ex3` Alias `x0..x3`!!)**:
   - On AIE2P, the 576-bit BFP16 registers `ex0..ex3` physically alias the 512-bit vector registers `x0..x3` (`exk = {xk, ek}`)!
   - Issuing `vbcst.16 x0, r2` (e.g., broadcasting `0.0f` for masking) while `ex0` holds live BFP16 data (such as `p0_T_A` after `bfp_A0`) **silently zeroes all 64 mantissas of `ex0`**, collapsing `DENSE_CAUSAL` cosine from `0.9997 → 0.9504`!
   - **Rule**: NEVER touch `x0..x3` while `ex0..ex3` are live; use a non-aliasing vector register (`x6` placed after `sh_p0Bh` and before `sh_aBl`, with `sh_aBl` ordered `after=[sh_p0Bh, zp_B1l, zp_B1h]`).
2. **V14.1 Full-FP32 Post-`vexp2` Bitwise-Masked QSA ASM (`gen_qsa_v12_asm.py`: `fa_hex_noncausal_masked_asm`)**:
   - Applies exact 4-pool block-sparse masks **after `vexp2`** via `vsel.16` against `x6 = 0.0f` so even huge masked logits (`+512 → +inf` after `vexp2`) become exact `0.0f` with **0 NaN** (verified across 6 huge-logit torture tests!).
   - VLIW slot discipline: `rest_r16` (`mov r16, r7`) MUST be in the `"mv"` slot (`after=[(mB6, 6)], lat=2`, never `"alu"` colliding with `vconv.fp32.bf16`!), and `zero_r2` MUST depend on `after=[sA2, sB2]`.
   - **Silicon Result**: `.text = 16,000 B <= 16,384 B`, **`1,508c / KV-tile`** (down from `1,559c`), `DENSE_CAUSAL = 0.999695`, `QSA_4POOL_SPARSE = 0.999753`, **100.00% bit-for-bit identical to unmasked V12 (`max_diff = 0.0, bit_eq_frac = 1.0`)**, cutting 10L live QSA NPU from **`1,570.2 → 1,226.9 ms` (`-343.3 ms`)**!

---

## 6. Native Nonlinear Units, Slot Map, and Peano Pipeliner Limits (12-12, `hc_upgm` post core)

### Native `vexp2` / `vtanh` are piecewise linear (silicon probe `probe_nonlinear.py`, every bf16 input)
- **`vexp2`** (16 lanes, reads an fp32 accumulator `bm`, writes bf16): `x >= 0`: `trunc7(2^n (1 + f))`; `x < 0`: `|x|`
  goes to 16-bit fixed point, `f` = one's complement `(2^16 - 1 - fb) / 2^16`, `n = -floor(|x|) - 1`, then truncation
  to bf16 (1 ulp low at exact grid values, e.g. `exp2(-3) = 0.124512`). Integers are exact. Relative error up to
  **`+6.15%`**, biased high (mean `+3.5..4.6%`). Off-grid fp32 inputs are first truncated to bf16 (toward zero).
- **`vtanh`**: `tanh(x) = x` for `|x| <= 0.5` (`+8%` at 0.5), nodes off the curve (`tanh(1) = 0.777`, `tanh(2) = 0.96875`,
  `tanh(3) = 1.0`). As a sigmoid (`0.5 + 0.5 tanh(g/2)`) the bias reaches `+9e-3`: **WikiText2 PPL +0.32%** in the HC
  gated mean. Every kernel that uses native `exp2` (silu / SwiGLU, softmax, GDN decay) inherits the `exp2` error.
- **Exact correction of `exp2`** (bf16 emulation): `E = exp2(-|a|) = P2 * z` with `P2 = E & 0xFF80` (2^n, exact) and
  `z = (E & 0x007F) | 0x3F80` (1.mantissa); true `2^-|a| = P2 * w(z)`, `w ~ 2^(z - 1 + 2^-7)` (the `2^-7` is the one's
  complement + truncation offset for `|a| >= 1`). Degree-2 `w`: `t = d0 * P2 + E * (d1 + d2 z)` (one `vmul` + one `vmac`).
- **Bf16 Horner rule**: keep additive constants in the accumulator as fp32 (only the leading coefficient and the
  multiplicands are bf16). Rounding the addends to bf16 alone left a `-6.4e-4` bias in a degree-5 `1/(1+t)`.

### Slot map (from the silicon-verified generators)
- **ST**: `vconv.bf16.fp32` (srs acc -> bf16), `vst`, `vst.conv.*`, `vconv.bfp16ebs8.fp32`.
- **MV**: `vconv.fp32.bf16` (ups), `vexp2`, `vtanh`, `vband/vbor`, `vsel.16`, `vmax_lt.bf16` (max + lane mask in `r`),
  `vbcst`, `vmov`, `vshuffle`.
- **VEC**: `vmac.f`, `vmul.f`, `vadd.f`, `vsub.f`, `vclr`. Loads: `vlda` (LDA), `vldb` (LDB). Cascade `vmov bm, scd`
  co-issues with MV ops.
- An exp2 + polynomial sigmoid is ST-bound: every Horner step costs one srs pair (2 ST) per 64 lanes.

### Peano traps
- **`G_FNEG <32 x s16>` cannot be legalized**: int16 `bit_or/bit_xor` with a literal `0x8000` on a bf16-cast vector is
  pattern-matched to fneg/fabs and the backend aborts. Load the mask through a `volatile int16_t` and broadcast it.
- **Ask the pipeliner why**: `-Rpass-analysis=pipeliner -Rpass-missed=pipeliner` (returned on stderr by
  `repack.compile_peano_cc`). Loops with a native `exp2` + 4-step Horner chain report **"Unable to find schedule"**
  (fused or split into 3 loops; `pipeline_initiation_interval`, `-aie-force-postpipeliner`, larger stage limits and
  unroll 2/4 do not help: ~85-100 bundles per 64 lanes). BFP16-stream loops (`in >> xb`, decode, `vmac`, store) get
  `II = 18-22`. Plan hand ASM for long elementwise chains.
