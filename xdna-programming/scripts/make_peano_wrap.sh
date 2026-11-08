#!/bin/bash
# Make a private Peano (llvm-aie) root whose opt and llc are wrappers, so a Triton-XDNA build
# can log and rewrite the core compiler calls without rebuilding aiecc or the mlir-aie wheel.
# Same wrapper as ~/src/torch-xdna/tools/npu_trace/make_peano_wrap.sh, but into a directory
# you choose (the original rewrites torch-xdna's shared tools/npu_trace/peano_wrap).
#
# usage: make_peano_wrap.sh OUT_DIR [peano root, default: the sandbox llvm-aie wheel]
#   prints the absolute OUT_DIR; then  export LLVM_BINARY_DIR=OUT_DIR/bin
#   (Triton-XDNA passes LLVM_BINARY_DIR's parent to aircc as --peano)
# Read at build time:
#   PEANO_WRAP_LOG       log every opt / llc call (proves the wrapper ran)
#   PEANO_OPT_PRE_SED    sed -E expression applied in place to opt's input .ll first, e.g.
#                        round-to-nearest-even instead of the wheel's floor at core entry:
#                        's/@llvm\.aie2p\.set\.ctrl\.reg\(i32 1, i32 0\)/@llvm.aie2p.set.ctrl.reg(i32 1, i32 12)/'
#   PEANO_OPT_EXTRA      appended to opt's arguments
#   PEANO_OPT_POST       a second opt pass pipeline over opt's output (PEANO_OPT_POST_FLAGS options)
#   PEANO_LLC_REAL       run this llc instead of the wheel's (e.g. a patched build)
#   PEANO_LLC_EXTRA      appended to llc's arguments
set -e
W=${1:?usage: make_peano_wrap.sh OUT_DIR [peano root]}
real=${2:-$HOME/src/Triton-XDNA/sandbox/lib/python3.13/site-packages/llvm-aie}
[ -x "$real/bin/opt" ] && [ -x "$real/bin/llc" ] || { echo "no Peano opt/llc under $real" >&2; exit 1; }
mkdir -p "$W/bin"
W=$(cd "$W" && pwd)
for d in include lib share; do [ -e "$real/$d" ] && ln -sfn "$real/$d" "$W/$d"; done
for f in "$real"/bin/*; do
  b=$(basename "$f"); [ "$b" = opt ] || [ "$b" = llc ] || ln -sfn "$f" "$W/bin/$b"
done
rm -f "$W/bin/opt" "$W/bin/llc"
cat > "$W/bin/opt" <<OPT
#!/bin/bash
[ -n "\$PEANO_WRAP_LOG" ] && echo "opt \$*" >> "\$PEANO_WRAP_LOG"
REAL=$real/bin/opt
out=""; in=""; prev=""
for a in "\$@"; do
  [ "\$prev" = "-o" ] && out="\$a"
  case "\$a" in *.ll) [ "\$prev" != "-o" ] && in="\$a";; esac
  prev="\$a"
done
if [ -n "\$PEANO_OPT_PRE_SED" ] && [ -n "\$in" ]; then sed -E -i "\$PEANO_OPT_PRE_SED" "\$in"; fi
\$REAL "\$@" \$PEANO_OPT_EXTRA || exit \$?
if [ -n "\$PEANO_OPT_POST" ] && [ -n "\$out" ]; then
  \$REAL -S --passes="\$PEANO_OPT_POST" \$PEANO_OPT_POST_FLAGS "\$out" -o "\$out.post.ll" && mv "\$out.post.ll" "\$out"
fi
OPT
cat > "$W/bin/llc" <<LLC
#!/bin/bash
[ -n "\$PEANO_WRAP_LOG" ] && echo "llc \$*" >> "\$PEANO_WRAP_LOG"
exec \${PEANO_LLC_REAL:-$real/bin/llc} "\$@" \$PEANO_LLC_EXTRA
LLC
chmod +x "$W/bin/opt" "$W/bin/llc"
echo "$W"
