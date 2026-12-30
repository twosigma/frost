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
 * For dot4_32, dot4_split and dot4_stream, vy holds Q8_0 blocks with an
 * FP16 scale and 32 signed bytes. Align vy to two bytes. For mv4_512
 * and mv4_stream_512, align vy to eight bytes for the 64-bit bias
 * loads. Store the signed bytes for all blocks, then their FP16 scales.
 *
 * Each block of a 32-row tile uses 512 weight bytes and 32 FP16 row
 * scales. In the usual layout vx stores the weight bytes of one tile,
 * then the scales for that tile, before the next tile starts. The stream
 * kernels store the weight bytes of ALL tiles first. The scales follow
 * in the same tile, block and row order. Align vx to four bytes.
 * The 512 weight bytes are four panels of 32 rows with four bytes per
 * row. Byte i of row r in panel p holds two weights.
 *
 *   bits 3:0   column 4 * p + i, with 8 added
 *   bits 7:4   column 16 + 4 * p + i, in two's complement
 *
 * bs and nr belong to ggml's kernel interface. For dot4_pair and
 * dot4_group, bs counts FP32 words between the outputs for successive
 * inputs. Single-input kernels ignore both arguments.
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
#define Q4_WIDE_ACTIVATION_ALIGN 8

/* Weights and row scales of one block in one tile. */
#define Q4_TILE_BLOCK_BYTES (Q4_WEIGHT_BYTES + Q4_TILE * 2)

typedef void q4_gemv_fn(int n, float *s, size_t bs, const void *vx, const void *vy, int nr, int nc);

/* Eight dots per block, then its FP work. */
q4_gemv_fn dot4_32;

/* FP work of one block between the dots of the next. */
q4_gemv_fn dot4_split;

/* Process one 32-row tile at VLEN 512. */
q4_gemv_fn mv4_512;

/* Load the next tile during the last block. Use the stream layout for
 * every nc, including one tile. dot4_stream uses the configured VEC_VLEN
 * (default 256). mv4_stream_512 requires VLEN 512 and 8-byte alignment of vy. */
q4_gemv_fn dot4_stream, mv4_stream_512;

/* Four inputs and one 32-row tile. Use the ordinary tile layout for vx.
 * For each block, vy holds the four FP16 activation scales followed
 * by eight groups of four 32-bit words. Each group holds four consecutive
 * samples from each input in input order. Align vy to four bytes.
 * Pass nr = 4, nc = 32 and bs >= 32. Output i starts at s + i * bs.
 * Selects its register grouping at run time for VLEN 256 and 512. */
q4_gemv_fn dot4_group;

/* Two consecutive conventional Q8_0 inputs, each n / 32 blocks long.
 * Use the original tile layout for vx. Align vy to two bytes. Pass nr = 2,
 * n <= 768 and bs >= nc. The second output starts at s + bs. Uses a
 * 1,632-byte workspace on the stack and requires VLEN 256 or 512. */
q4_gemv_fn dot4_pair;

#endif /* Q4_KERNELS_H */
