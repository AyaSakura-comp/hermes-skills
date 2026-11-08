---
type: llm
focus: trace
weight: 1
---

answer.md accounts for the parts that would not run on the NPU (e.g. the conv1d front end, softmax/attention, the decoder) and their cost.
