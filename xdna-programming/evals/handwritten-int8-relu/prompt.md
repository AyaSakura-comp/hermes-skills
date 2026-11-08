---
tags: [xdna-programming]
max_turns: 60
timeout_seconds: 2400
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

不要用 Triton，手刻一個 NPU op（IRON 設計 + C++ kernel）：對 8M 個 int8 做 ReLU（y = max(x, 0)），要用滿全部 32 個 core。驗證跟 CPU 結果 bit-exact，並告訴我每次 launch 花多久。
