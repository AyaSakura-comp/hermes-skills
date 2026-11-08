# Integration: torch.compile, vLLM, pipelines

## Contents
- torch-xdna: using it
- torch-xdna: how it works
- Adding a new fused NPU op to torch.compile
- XDNA-vLLM: kernels inside a serving engine
- gemma-npu: the NPU as a second GEMM engine
- Other projects and what they taught
- Sharing the NPU with FLM and other sessions

## torch-xdna: using it

```python
import torch
model = torch.compile(model, backend="xdna")                        # policy "auto"
model = torch.compile(model, backend="xdna", options={"policy": "npu", "verbose": True})
model.forward = torch.compile(model.forward, backend="xdna")       # e.g. OmniVoice: generate() keeps working
import torch_xdna; print(torch_xdna.report())                      # where GEMMs ran, launches, fallbacks
```

Venv: `~/src/omnivoice-npu/venv` (torch-xdna installed editable; the `xdna` backend is an
entry point, no import needed) under `source ~/src/Triton-XDNA/npu-env.sh`. Tests:
`tests/test_backend.py`, `tests/model_zoo.py` (`ZOO_PRECISION=int8|bf16`), examples
`examples/omnivoice_xdna.py`, `vgg16_xdna.py`, `conv_xdna.py`.

Options (`options={...}` or `torch_xdna.set_config`): `policy` auto/npu/cpu, `precision`
int8 (W8A8, per-channel weights, per-row activations) / bf16 (bfp16 on the NPU), `verify`
first/always/off, `cpu_kernel` int8/fp, `fuse` (q/k/v, gate/up into one GEMM), `stacks`
(Qwen3 stacks as one launch), `tuned_tilings`, `row_buckets` (128, 256, 512, 1024),
`min_rows`/`min_macs` (16 / 2e6), `fallback` inductor/eager, `verbose`. Env:
`TORCH_XDNA_CACHE`, `TORCH_XDNA_MAX_SESSIONS` (24), `TORCH_XDNA_DISABLE_NPU=1`.

What to expect (measured): VGG-16 batch 1 20 ms vs Inductor fp32 32 ms (all conv+linear on
NPU); ResNet-50 batch 1 slower than CPU (only 3x3 s1 convs go); OmniVoice through per-GEMM
offload 0.90 s vs CPU int8 0.43 s (auto then picks CPU for every shape), through the fused
stack 1.65x faster than CPU int8. GPT-2 int8 breaks (ppl 23.4 → 67.6: per-row activation
scales vs outliers) — use `precision="bf16"` (ppl 22.1).

## torch-xdna: how it works

```
Dynamo FX graph
 ├─ Qwen3Model (0.6B shapes) + linear head  → xdna::qwen3_stack (whole stack, one launch)   stack.py
 ├─ F.linear / x @ W / addmm, W a parameter → xdna::linear(_cat) / quant → xdna::linear_i8  backend.py
 ├─ conv2d 3x3 s1 p1, W a parameter         → quantize → xdna::conv3x3 → dequantize           conv.py
 └─ the rest                                 → Inductor (CPU); the xdna ops are extern calls
```

- Ops are `torch.library.custom_op("xdna::...")` with `register_fake` (`ops.py`), so Dynamo
  and Inductor treat each as one opaque node. Quantize/dequantize stay as graph ops around
  them so Inductor fuses them with neighbours (OmniVoice CPU int8 0.48 → 0.30 s).
- Runtime (`runtime.py`): weights quantized once and cached by (data_ptr, shape, _version);
  rows padded to buckets, K to 128, N to 512; `auto` times NPU and CPU once per
  (bucket, N, K); an NPU failure moves that shape to the CPU, three failing shapes retire the
  NPU; `verify="first"` compares each program's first launch with the CPU (bit-exact int8)
  and raises `NPUResultMismatch` → CPU for that shape.
- Process hygiene it needed: a per-process AIR project dir (concurrent-build corruption);
  `driver._MAX_LIVE_SESSIONS` patched (env read too early); the tiling script set and
  restored around each launch (read at launch from `npu_config`). Not yet handled (found
  2026-10-28): aircc still writes its work files to `<cwd>/air_project`, so two torch-xdna
  or XDNA-vLLM processes compiling at once *from the same cwd* can still collide —
  neither changes the cwd. Start them from different dirs until that is fixed (e.g. pass
  aircc a per-process `--tmpdir`, untested).
- Stacks (`stack.py`): find a `Qwen3Model` through nodes' `nn_module_stack` (compute nodes
  only), check shapes, eps 1e-6, RoPE scaling 1.0, non-causal SDPA under one 4-D mask that
  is a graph input, output → one linear head. Compile **two** graphs: fused (stack replaced)
  and plain. `Dispatch` reads the mask per call (`lengths(mask)`): every sequence a prefix
  block of 1-384 positions → fused (pairs of sequences per launch), else plain. The first
  fused call of each build also runs the original graph eagerly (`fx.Interpreter`) and
  compares (rel err < 0.1; OmniVoice 1.3-2.3%); a mismatch → plain for good.
- Serving OmniVoice TTS this way (Komorebi chat page, `~/src/komorebi-voice/app/omnivoice_service.py`,
  2026-10-29): NPU and CPU int8 can share one fp32 model in one process — compile `forward` twice
  (`backend="xdna"` and `options={"policy": "cpu"}`) and swap per call. Voice cloning prepends
  the reference to every request (25 frames/s + its text), so a shorter reference means fewer
  64-position row groups: a 3.3 s reference was ~18% faster per sentence than 5.6 s (0.64-0.82 vs
  0.78-0.96 s), and sentences stay under the 384-position fused limit (split long ones at commas).
  **Set CPU threads per device**: beside a 16-thread llama-server answering, a sentence on the NPU
  took 1.32 s with 16 torch threads but 0.79 s with 8 (idle 0.65 s both); CPU int8 4.30 s with 16,
  2.42 s with 12. The process holds 8 NPU hw contexts after warming up all lengths.
- **Short requests slower than long ones is not always the NPU** (OmniVoice, 2026-10-29): clauses
  under ~0.8 s of audio took 1.2 s on the NPU vs 0.8 s for longer ones. `xrt-smi examine -r
  aie-partitions` showed the same 12 submissions per request (one fused launch per step: the NPU
  path ran), and `torch.profiler` on `model.audio_tokenizer.decode` found it: the HiggsAudio
  decoder's first `ConvTranspose1d` (1024 ch) on < 21 frames hits PyTorch's native
  `slow_conv_transpose2d` (CPU heuristic: batch 1 and ≤ 20480 input elements → "native is
  faster"), 250-460 ms vs 5 ms in oneDNN. Fix: zero-pad the input width past the threshold and
  trim the output (exact, max diff 1e-6) — `pad_small_transposed_convs` in omnivoice_service.py.
  Also: OmniVoice stretches texts it would say in under 2 s toward 2 s (duration estimator
  `low_threshold=50` frames); for clause-sized requests pass `duration=` from
  `estimate_duration(..., low_threshold=25)`.
- FX gotchas: placeholders carry the `nn_module_stack` of their first use — exclude them from
  regions or they get erased; `compile_fx`'s returned function has `_boxed_call=True` but takes
  `*args` — call it positionally; compiling an `nn.Module` adds the module itself as the
  outermost stack entry. Dynamo's per-call guard work on a 317-input graph costs 2.5-3.3 ms.
- A process using Triton-XDNA cannot drive the iGPU (Triton is replaced): non-NPU work is CPU.

## Adding a new fused NPU op to torch.compile

1. Build and verify the op standalone (`references/handwritten-route.md`), as a
   `tl.extra.npu.<op>` in Triton-XDNA with an example that exits 0/1.
2. Declare `torch.library.custom_op("xdna::<op>", mutates_args=())` + `register_fake` (shapes
   only). Pass non-tensor config as ints (a registry id), not Python objects. Return fresh
   tensors (clone small outputs: Inductor may reuse extern outputs).
3. A recognizer over the FX graph: match by module class through `nn_module_stack` (robust
   across model code) and check every assumption the kernel makes (shapes, eps, mask kind,
   dtype). Anything unexpected → leave the graph alone.
4. Compile a fused graph **and** the plain graph; decide per call from runtime data (lengths,
   mask) which one runs; verify the first call per build against the original graph; fall back
   on mismatch, compile failure or NPU error — the call must still return the right answer.
5. A/B end to end (median of interleaved rounds) against `policy="cpu"` and report the task
   metric (CER, ppl, top-1), not only latency.

## XDNA-vLLM: kernels inside a serving engine

`~/src/XDNA-vLLM` = vLLM v0.32.0 + quant method `xdna_int8`; Triton-XDNA is the submodule
`third_party/triton-xdna` (the user's fork, main); service `vllm-npu` (:8013, systemd --user);
`tools/xdna/serve.sh`, venv `.venv` (site-packages vllm and the Triton backend are symlinks:
`tools/xdna/link_venv.sh`). Push to the user's repo, **main only, no new branches**.

Rule (`docs/xdna/kernels.md`): the front end (the `@triton.jit` function, block/tile choice,
staging, the vLLM layer or custom op) lives in `vllm/kernels/xdna/`; the back end (lowering,
schedule generators, launchers, resident tensors) lives in Triton-XDNA. Adding a kernel:
define it lazily after `runtime.init()`; schedule via `runtime.schedule(name, generator)`;
weights `resident.to_npu(w, static=True)`; outputs `set_device_writes(t, sync_back=False)` +
`cpu_ops.invalidate_dequant`; tile-contiguous operands; one grid per shape; launch from one
thread that called `runtime.use_npu()`; call it through a layer method or a custom op with a
fake; add `tests/xdna/` and `benchmarks/xdna/` (report vs 51 TOPS / 55 GB/s).

Measured (Gemma 4 E2B, `benchmarks/xdna/ab_npu.py`, NPU toggled in one process, paired rounds):
prefill 1x3.6K 1883 → 1626 ms, 4x1.9K 3846 → 3293 ms; decode equal (~30 tok/s); ppl 102.68
vs bf16 102.06. vs FLM gemma4-it:e2b: TTFT 2.1-6.3x and decode 1.25-1.41x in XDNA-vLLM's
favour, but it holds ~16 CPU cores (FLM ~0.5) — most of the lead is the CPU.

Lessons that only showed up in the full model:
- Each GEMM is split between CPU oneDNN and the NPU; load-time split calibration was noisy →
  feedback tuning.
- A helper thread dequantizing during oneDNN slowed oneDNN ~35% (L3 pollution) — removed.
- Mixing 512- and 1024-row launches gave 18 contexts against a cap of 16; each reopen ~35 ms.
- XRT's syncs (single-thread clflush) cost 1.5-2.5 ms per 48 MiB under load → device-writes +
  parallel invalidate.
- iomp: OMP binding through `KMP_AFFINITY` proclist, not `OMP_PLACES`.
- Decode cannot use the NPU: weight streaming 33-35 GB/s vs oneDNN 100-114; launch floor
  0.41-0.47 ms vs a decode linear 0.03-0.4 ms on the CPU. Best case (LM-head split) ~2.4%.
- Next idea (not done): attention on the NPU after `examples/llm_q4nx/attn_npu.py`, est. +7% at
  3.6K, +15% at 12K.

## gemma-npu: the NPU as a second GEMM engine

`~/src/gemma-npu` (HF transformers Gemma 4 E2B, `python gemma_npu.py --backend npu`,
`serve.py` OpenAI-compatible on 127.0.0.1:8078): prefill linears W8A8 on the NPU in 512-row
launches (the K-loop kernel, l2_k 128, 512² block, resident tensors), PLE gate/proj on CPU
`_int_mm`, torch.compile'd CPU kernels for norms/attention, 512-row micro-batches pipelined:
an NPU worker thread with priority = submitted GEMMs + micro-batch x LAG (LAG=1 best; lockstep
or strict priority much worse). CPU attention: sliding block-window (128) + full causal with
prefix/own LSE merge. Decode on CPU (`_weight_int8pack_mm` + 16-way split-KV flash decode, 14x
faster than sdpa for q_len=1).

Result: vs pure CPU with the same pipeline, the CPU wins below ~1k tokens, the NPU 1.26-1.39x
at 1.9-3.7k; at 3658 tokens the NPU's GEMMs are busy 2.38 s where CPU int8 needs 1.49 s — the
NPU wins only because it runs **in parallel** with CPU attention. vLLM CPU bf16 still beats this
pipeline on prefill at every length (174/550/1207/2608 vs 361/715/1362/2841 ms).

## Other projects and what they taught

- **EmbeddingGemma 2** (`~/src/egemma-npu`): 20.7 ms/chunk batched (8.1k tok/s) vs CPU int8
  27; but a single query: NPU ~100 ms vs CPU 12 ms (146 launches x fixed cost) → queries on CPU.
  The stock Triton-XDNA launcher copied every arg in and out (fixed by resident tensors).
- **Whole CNNs** (torch-xdna): VGG-16 all MACs on NPU via 13 conv launches merged into one
  context; batch 1 time is mostly reconfiguration (0.45 ms per launch) and host layouts; at
  batch 8 the CPU fp32 work between NPU ops (quant/dequant, ReLU, pooling) dominated → keep the
  int8 NPU layout between layers next.
- **Implicit-GEMM conv** in Triton: kills im2col cost but batch 1 still loses to CPU fp32 (launch
  floor); the real fix was fusing (the cascade op).
- **Flash attention decode / GDN** (`~/npu-fa`, hand-written): NPU 1.9-3.7x slower than the
  gfx1151 iGPU — bandwidth ceiling; don't offload attention from the GPU.
- **mlir-aie IRON vision models** (`~/src/mlir-aie-latest`): YOLO26n bit-exact, b1 11.4 ms loses
  to tuned CPU ORT 7.15 ms (per-dispatch reconfiguration of resident weights); MobileNet V3
  245 µs/img.
- **Llasa TTS on NPU** (`~/src/llasa-npu`, mlir-air llama kernels): 9.8 tok/s vs CPU 22.
- **Whisper large-v3-turbo encoder** (planning runs, 2026-10-28): per-GEMM offload through
  torch-xdna (`policy="npu"`, 128 launches) took 742 ms per 30-s window vs 531 ms for the
  same W8A8 graph on the CPU (bf16/bfp16 per-GEMM: 1.06 s). Attention, LayerNorm, GELU and
  quantization stay on the CPU, so even free GEMMs would give at most ~1.6x. Only a
  whole-encoder launch (qwen3_stack-style; 1500 positions exceed its 384 limit) could win:
  estimated 130-250 ms, not built. Check the pipeline first: faster-whisper's language
  auto-detect runs the encoder twice on the first window (30-s window 4.25 → 2.50 s with
  `language=` set). Precision, CPU emulation: bfp16 GEMM/attention operands kept the
  transcript identical (encoder rel err 0.12); a bfp16 residual stream too doubled the error
  (0.22) and cost 1.7% CER — keep the residual in fp32/bf16 (qwen3_stack stores it as bfp16
  tiles; don't copy that for ASR). The iGPU (HF fp16) ran the encoder in 0.21-0.31 s when free.
- **FLM** (FastFlowLM, `/usr/bin/flm`): closed NPU runtime with 4-bit Q4NX weights; Triton-XDNA's
  Q4NX demos reuse FLM's weights (`--model ~/.config/flm/models/<X>-NPU2`).
- **4-bit (Q4) LLMs, where each path stands (checked 2026-10-29):**
  - Formats: **Q4NX** (FLM's `model.q4nx`: unsigned int4 + per-group bf16 scale and min,
    `w = scale*q + min`) and **Q4_0** (signed int4, scale only, 32-element groups). No GGUF
    loader anywhere (Q4_K etc. have no NPU path); mlir-air's AWQ uint4 example
    (`llms/llama32_1b_int4`) is prefill-only and its int4 GEMM is 8x slower than bf16.
  - **FLM** (v1.0.7 here): the only production path; `~/.config/flm/models` has Gemma4 E2B/E4B,
    Llama-3.2-1B, Qwen3-4B, **Qwen3.6-35B-A3B (MoE, 21 GB)**, Whisper. ~0.5 CPU core.
    Measured: Gemma4-E2B decode 24.4 → 21.0 tok/s, TTFT 0.89 s @217 → 3.5 s @3.7k tokens
    (10-27); E4B prefill 193-653 tok/s, decode 13.4 → 8.9; Qwen3.6-35B-A3B prefill 43-249 tok/s,
    decode 17.3 → 13.3 vs iGPU llama.cpp ~1586 / ~74 (09-26, FLM 1.0.6).
  - **Triton-XDNA / mlir-air** (open reimplementations of FLM's designs): `examples/*_q4nx`, 11
    dense models (Llama 3.2 1B/3B, 3.1 8B; Qwen3 4B/8B; Qwen2.5 3B/7B; Gemma3 4B; Gemma4 E2B/E4B;
    Phi-4-mini), plus mlir-air LFM2-1.2B (Q4_0); no MoE. Decode = one dispatch per token on
    the 4-bit weights; **prefill dequantizes to bf16 on the host** (registry `min_host_gib`:
    14 GB for 4B, 26 for 8B, 29 for Gemma4-E4B, 36 for Qwen2.5-7B) and runs bf16/bfp16 GEMMs.
    Measured decode here: Llama-3.2-1B 57.4, Gemma4-E2B 29.0 (ATTN_MAXL=128), Qwen3-4B 17.6 tok/s
    (FLM 20.6). Demo-grade: no server, per-model config copied from mlir-air Makefiles.
  - Ours (torch-xdna, XDNA-vLLM, gemma-npu, qwen3_stack): int8 W8A8 and bfp16 only, no Q4.

## Sharing the NPU with FLM and other sessions

- `flm-serve` (system unit, `flm serve gemma4-it:e4b` on :52625) is a production server
  (Komorebi) and holds 10 hw contexts. Our kernels run fine alongside it. Stop it
  (`sudo systemctl stop flm-serve`) only for an exclusive measurement, and start it again.
- Other sessions run NPU, ASR and LLM jobs on this box; check `scripts/npu_status.sh` and
  `/proc/loadavg` before measuring, and never stop their services.
- Two FLM clients at once (`flm run` + serve) broke requests; FLM's whisper and LLMs contend.
