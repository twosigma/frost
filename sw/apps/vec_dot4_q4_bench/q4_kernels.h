/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

/**
 * Matrix-vector product with a packed 4-bit matrix at VLEN 256 and 512.
 *
 * The n columns are cut into blocks of 32 and the nc rows into tiles of 32.
 * Both counts are positive multiples of 32. Each output word is
 *
 *   s[r] = sum over blocks b of dot(r, b) * (row_scale[r][b] * scale[b])
 *
 * where dot(r, b) is the exact integer dot product of row r's 32 weights with
 * the block's 32 activations. The sum starts at +0 and runs in block order,
 * one FP32 fused multiply-add per block, in the rounding mode of frm. The FP
 * flags accumulate in fflags.
 *
 * At VLEN 256, vy holds ggml Q8_0 activation blocks: an FP16 scale, then
 * 32 signed bytes. At VLEN 512, vy holds the signed bytes for all blocks,
 * then their FP16 scales.
 *
 * vx holds the weights, one tile after the other. A tile stores 512 bytes of
 * weights per block, then 32 FP16 row scales per block. The 512 bytes are four
 * panels of 32 rows with four bytes per row. Byte i of row r in panel p holds
 * two weights:
 *
 *   bits 3:0   column 4 * p + i, with 8 added
 *   bits 7:4   column 16 + 4 * p + i, in two's complement
 *
 * bs and nr belong to ggml's kernel interface. The kernels ignore them.
 */

#ifndef Q4_KERNELS_H
#define Q4_KERNELS_H

#include <stddef.h>

/* Columns per block and rows per tile. */
#define Q4_BLOCK 32
#define Q4_TILE 32

#define Q4_PANEL_BYTES 128
#define Q4_WEIGHT_BYTES 512
#define Q4_ACTIVATION_BYTES 34

/* Weights and row scales of one block in one tile. */
#define Q4_TILE_BLOCK_BYTES (Q4_WEIGHT_BYTES + Q4_TILE * 2)

typedef void q4_gemv_fn(int n, float *s, size_t bs, const void *vx, const void *vy, int nr, int nc);

/* Eight dots per block, then its FP work. In FROST RTL simulation it runs at
 * the same speed with either FROST_DOT_FP_PAIR setting. */
q4_gemv_fn dot4_32;

/* FP work of one block between the dots of the next. In FROST RTL simulation it
 * is faster than dot4_32 on a core built with FROST_DOT_FP_PAIR=1 and slower on
 * one built without it. */
q4_gemv_fn dot4_split;

/* Process one 32-row tile at VLEN 512. */
q4_gemv_fn mv4_512;

#endif /* Q4_KERNELS_H */
