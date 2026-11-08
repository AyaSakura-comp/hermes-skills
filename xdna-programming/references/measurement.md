# Verification and measurement

## Contents
- Verification
- What to time
- A/B rules on this shared box
- Reporting against the roofline
- Time breakdown and traces
- Templates

## Verification

Check correctness before any timing; a fast wrong kernel has been cached and dispatched
"successfully" here more than once.

| arithmetic | criterion |
|---|---|
| int8 → int32 GEMM / conv, integer requant | **bit-exact** vs the CPU (`a.int() @ w.int()`; conv as fp32 conv of integer tensors, exact below 2^24; requant with the same rounding: round half up = `set_rnd(9)`) |
| bf16 operands on the MAC (bfp16) | relative norm error, ~1% per GEMM stage; state the bound and why (a wrong layout or mask costs far more) |
| bf16 elementwise | compare with torch's bf16 rounding; expect 100% equal after `set_rounding(conv_even)`, ~51% in the default floor mode |
| whole model | the task metric (top-1, cosine, ppl, CER from an ASR of generated audio), not just tensors |

Recipes:
- Inputs: random with realistic scale **and outliers** (a few large channels, as trained
  models have); for int8, full-range `randint(-128, 128)`.
- Cover every compiled variant: each row bucket / group count / partition / padding, the
  smallest and largest sizes, uneven pairs.
- Isolation for batched designs: change one sequence, the other's output must not move.
- Production guard: verify the first launch of each NPU program against the CPU (torch-xdna
  `verify="first"`, stack first-call check) and fall back on mismatch.
- If results differ between runs or after a parallel build: suspect a corrupted cached binary
  (concurrent builds in one AIR project dir) or a missing sync, not "noise".
- An NPU kernel compared with a CPU reference that rounds at different points will look
  worse than it is; build the reference with the same rounding points (`bfp_encode`) before
  hunting a bug.

## What to time

Report all three, separately:
1. **NPU launch alone** — `prog.run(...)` / a resident-tensor `kernel[grid]` with nothing to
   copy. This is what the hardware does.
2. **The op** — with packing/unpacking, quantization, syncs: what a caller pays.
3. **End to end** — the model or request (TTFT, `generate()`, images/s), where launches,
   context switches, CPU work in between and cache effects all show.

Never include the first call (compile, context creation, weight packing — seconds); report it
separately if it matters (startup). Warm up, then take the **median of ≥10-20**.

## A/B rules on this shared box

The box runs other services (the iGPU Qwen server, FLM on the NPU, ASR, other sessions'
builds and `pytest -n 64`); noise reached ±10% and one CPU baseline jumped 0.02 → 5.8 ms in
a spike. So:
- **Same process, interleaved rounds** (A B A B ...), medians per arm. XDNA-vLLM toggled the
  NPU with `collective_rpc` inside one server; torch-xdna compares policies in one script.
- Record `/proc/loadavg` before and after; prefer quiet windows; repeat if load > ~4.
- Keep a **control** that should not change (decode tok/s when changing prefill; the CPU arm)
  and require it to agree within ~1%.
- CPU baselines: 16 threads (32 is slower), the best CPU path available (Inductor, `_int_mm`,
  oneDNN via vLLM CPU, llama.cpp native) — beating a weak baseline is not a result.
- **A/B the full model**, not just the op: single-GEMM benchmarks hid three regressions in
  XDNA-vLLM (L3 pollution, sync cost, context thrash).
- Don't claim a speedup (or "free") that was not measured — say "estimated" for estimates.
- Same quantization on both sides, or say it differs (FLM is 4-bit Q4NX, ours int8).

## Reporting against the roofline

For each kernel give achieved TOPS (2·M·N·K / t) and GB/s (bytes moved / t) next to the
roofs: NPU 51 TOPS int8 (`xrt-smi validate -r gemm`; 61 theoretical) and ~55 GB/s; CPU 9.7
TOPS int8 / 118 GB/s. Then say what bounds it: launch floor, DDR, MAC, host layouts.
Examples: conv3x3 52.6 TOPS = 86% of 61; Triton GEMM ~7 TOPS = data-movement bound (26 GB/s
incl. int32 C); YOLO26n 1.2 TOPS = 2.4% (reconfiguration-bound); EmbeddingGemma 0.73 TOPS =
5% (launch-bound).

Arithmetic intensity check before building: ops / bytes from DDR. Below ~176 int8 ops/byte the
CPU's bandwidth roof is higher than the NPU's.

## Time breakdown and traces

- Per-launch fixed costs and their causes: `references/hardware.md` → Fixed costs.
- Host side: time each stage (pack, sync, launch, wait, unpack, CPU ops); for overlapped
  pipelines draw a Gantt (`time-break-down-analysis` skill, `scripts/plot_gantt.py`).
- NPU side: hardware trace (IRON `enable_trace`, or aircc `-trace-size` for Triton kernels; see
  the route references). Expect: VMAC share, lock stalls (DMA), cascade stalls, memory stalls.
- Static: kernel loop density from the Peano report (VMAC bundles / loop bundles).
- Who holds the NPU: `xrt-smi examine -r aie-partitions` (contexts per PID).

## Templates

Median timer:

```python
def median_ms(fn, reps=20, warm=3):
    for _ in range(warm): fn()
    ts = []
    for _ in range(reps):
        t = time.perf_counter(); fn(); ts.append(time.perf_counter() - t)
    return sorted(ts)[reps // 2] * 1e3
```

Interleaved A/B in one process:

```python
res = {"npu": [], "cpu": []}
for _ in range(rounds):
    for arm in ("npu", "cpu"):
        set_arm(arm)                     # e.g. torch_xdna.set_config(policy=arm) / toggle
        res[arm].append(median_ms(step, reps=5))
print({k: sorted(v)[len(v) // 2] for k, v in res.items()}, open("/proc/loadavg").read())
```
