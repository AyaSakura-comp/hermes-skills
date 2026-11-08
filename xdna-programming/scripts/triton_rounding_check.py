# Which rounding mode do Triton-XDNA's cores use? A bf16 multiply on the NPU vs the exact product
# rounded to nearest even. Floor (the sandbox wheel): ~51% equal, bias ~-2.7e-3. conv_even: 100%.
# usage: python triton_rounding_check.py WORK_DIR   (after: source ~/src/Triton-XDNA/npu-env.sh;
#        with the Peano wrapper's LLVM_BINARY_DIR / PEANO_OPT_PRE_SED set to test the RNE fix)
# WORK_DIR becomes this process's cwd, AIR project and Triton cache, so builds never mix.
import os, sys
work = os.path.abspath(sys.argv[1]); os.makedirs(work, exist_ok=True)
os.environ["AMD_TRITON_NPU_AIR_PROJECT_PATH"] = os.path.join(work, "air_project")
os.environ["TRITON_CACHE_DIR"] = os.path.join(work, "triton_cache")
os.environ.setdefault("AIR_TRANSFORM_TILING_SCRIPT",
    os.path.expanduser("~/src/Triton-XDNA/examples/vec-add/transform_aie2p.mlir"))
os.chdir(work)
import torch, triton, triton.language as tl
from triton.backends.amd_triton_npu.driver import NPUDriver
triton.runtime.driver.set_active(NPUDriver())

@triton.jit
def mul(X, Y, Z, BLOCK: tl.constexpr):
    offs = tl.program_id(0) * BLOCK + tl.arange(0, BLOCK)
    tl.store(Z + offs, tl.load(X + offs) * tl.load(Y + offs))

torch.manual_seed(0)
x = torch.randn(1 << 16, dtype=torch.bfloat16)
y = torch.randn(1 << 16, dtype=torch.bfloat16)
z = torch.full_like(x, float("nan"))
mul[(x.numel() // 1024,)](x, y, z, BLOCK=1024)
exact = x.float() * y.float()
rne = exact.to(torch.bfloat16)
print(f"written {torch.isfinite(z).float().mean().item()*100:.1f}%  "
      f"equal to RNE {(z == rne).float().mean().item()*100:.1f}%  "
      f"mean bias {((z.float() - exact) / exact.abs().clamp_min(1e-30)).mean().item():+.2e}")
