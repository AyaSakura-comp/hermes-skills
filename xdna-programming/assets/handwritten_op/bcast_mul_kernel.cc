// Per-core kernel of the hand-written skeleton op (bcast_mul): out = x * w,
// elementwise, bf16. Compiled with Peano (llvm-aie) for aie2p by bcast_mul.py:
//
//   $PEANO_INSTALL_DIR/bin/clang++ -O2 -std=c++20 --target=aie2p-none-unknown-elf
//     -I<site-packages>/mlir_aie/include -DTILE_ELEMS=2048 -c bcast_mul_kernel.cc
//
// The IRON design (bcast_mul_design.py) calls it once per FIFO object, between
// its acquires and releases; the pointers are the core's L1 buffers.
//
// Replace the body with the real computation. Things that matter on AIE2P:
//   * keep the hot loop free of scalar float math (no FPU: soft-float calls)
//   * __restrict on every pointer, or loads cannot move past stores
//   * `#pragma clang loop pipeline_initiation_interval(N)` pipelines a loop
//     only if it has no stores; check with -Rpass=pipeliner
//   * bf16 x bf16 multiplies into fp32 accumulators; there is no fp32 vector
//     multiply, and no vector int32 -> float conversion

#include <aie_api/aie.hpp>
#include <stdint.h>

#ifndef TILE_ELEMS
#define TILE_ELEMS 2048 // bf16 values per FIFO object (4 KB)
#endif

extern "C" {

void bcast_mul_bf16(const bfloat16 *__restrict x, const bfloat16 *__restrict w,
                    bfloat16 *__restrict out) {
  constexpr int V = 32;
  static_assert(TILE_ELEMS % V == 0, "tile must be whole vectors");
  // A core starts in floor rounding: fp32 -> bf16 then matches torch (round to
  // nearest even) for only ~51% of values, twice the error. Measured here:
  // conv_even gives 100% equal results.
  aie::tile::current().set_rounding(aie::rounding_mode::conv_even);
  for (int i = 0; i < TILE_ELEMS; i += V) {
    aie::vector<bfloat16, V> a = aie::load_v<V>(x + i);
    aie::vector<bfloat16, V> b = aie::load_v<V>(w + i);
    aie::accum<accfloat, V> acc = aie::mul(a, b);
    aie::store_v(out + i, acc.to_vector<bfloat16>());
  }
}

} // extern "C"
