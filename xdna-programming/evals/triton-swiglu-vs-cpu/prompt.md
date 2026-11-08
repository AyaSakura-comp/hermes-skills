---
tags: [xdna-programming]
max_turns: 60
timeout_seconds: 2400
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

幫我用 Triton 寫一個在 NPU 上跑的 SwiGLU kernel：out = silu(gate) * up，gate 和 up 都是 [2048, 3072] 的 bf16。要確認結果正確，然後跟 CPU 比速度，告訴我值不值得放 NPU。
