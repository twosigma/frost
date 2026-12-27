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
 * Packed 4-bit matrix-vector kernels: test and benchmark.
 *
 * VLEN 256 runs dot4_32 and dot4_split. VLEN 512 runs mv4_512. The
 * program compares each with a scalar reference: every FP32 word, the FP
 * flags, the vector CSRs and the words next to the output. It does so for one
 * to four blocks of 32 columns in all five rounding modes, with data that
 * raises no flag, NX, NV or both, and for the two matrices it then times,
 * 128 rows by 288 columns and 64 rows by 768 columns.
 *
 * FROST_Q4_KERNEL in the Makefile selects what is timed:
 *   auto         select the fastest available kernel at startup (default)
 *   dot4_32      select the serial kernel at VLEN 256
 *   dot4_split   select the split kernel at VLEN 256
 *   mv4_512      select the panel kernel at VLEN 512
 *   both         time all available kernels and check auto at VLEN 256
 *
 * The output reports the selected kernel and the cycles per 512 weights for
 * each timed kernel and matrix. When two kernels are available, auto also
 * prints the startup comparison.
 */

#include "q4_kernels.h"
#include "vec_test.h"

struct shape {
    uint16_t columns;
    uint16_t rows;
};

/* One to four blocks leave dot4_split at its first block, at either block of
 * its loop, and after the loop has repeated. */
static const struct shape edge_shapes[] = {{32, 64}, {64, 32}, {96, 32}, {128, 32}};
static const struct shape timed_shapes[] = {{288, 128}, {768, 64}};
static const struct shape probe_shape = {256, 32};

#define MAX_ROWS 128
#define MAX_BLOCKS (768 / Q4_BLOCK)
#define MAX_TILE_BLOCKS (2 * MAX_BLOCKS)

/* Guard words surround the output. */
#define GUARD 0x5a35caffu
#define GUARD_WORDS 16
#define OUTPUT_WORDS (GUARD_WORDS + MAX_ROWS + GUARD_WORDS)

/* The kernels read and write cached DDR with either MEM_CONFIG. Low-BRAM code
 * cannot reach .ddr_bss PC-relatively; load the addresses. */
#define DDR_BSS __attribute__((section(".ddr_bss"), aligned(64)))
static DDR_BSS uint8_t weight_buf[MAX_TILE_BLOCKS * Q4_TILE_BLOCK_BYTES];
static DDR_BSS uint8_t activation_buf[MAX_BLOCKS * Q4_ACTIVATION_BYTES];
static DDR_BSS uint8_t panel_activation_buf[MAX_BLOCKS * Q4_ACTIVATION_BYTES];
static DDR_BSS uint32_t output_buf[OUTPUT_WORDS];
static uint8_t *volatile const weights = weight_buf;
static uint8_t *volatile const activations = activation_buf;
static uint8_t *volatile const panel_activations = panel_activation_buf;
static uint32_t *volatile const output = output_buf;

/* Reference: integer dot products by row and block, then the FP32 words. */
static int32_t dots[MAX_TILE_BLOCKS * Q4_TILE];
static uint32_t expected[MAX_ROWS];

enum { DOT4_32, DOT4_SPLIT, MAX_KERNELS };
struct kernel {
    const char *name;
    q4_gemv_fn *run;
};

/* Adapt the shared 32-row panel to the benchmark's matrix-level interface. */
static void mv4_512_matrix(int columns,
                           float *result,
                           size_t output_stride,
                           const void *packed_weights,
                           const void *packed_activations,
                           int inputs,
                           int rows)
{
    const unsigned tile_bytes = columns / Q4_BLOCK * Q4_TILE_BLOCK_BYTES;
    const uint8_t *tile = packed_weights;
    for (int row = 0; row < rows; row += Q4_TILE) {
        mv4_512(columns, result + row, output_stride, tile, packed_activations, inputs, Q4_TILE);
        tile += tile_bytes;
    }
}

static const struct kernel kernels_256[] = {{"dot4_32", dot4_32}, {"dot4_split", dot4_split}};
static const struct kernel kernel_512 = {"mv4_512", mv4_512_matrix};
static const struct kernel *kernels;
static unsigned kernel_count;
static const uint8_t *kernel_activations;

enum { FLAG_NX = 1, FLAG_DZ = 8, FLAG_NV = 16 };
enum { ROUNDING_MODES = 5 };

/* EXACT:   largest integer sums of both signs, scales whose product is 1.
 * RANDOM:  random weights, activations and scales.
 * SPECIAL: random weights and activations, scales with infinities, NaNs,
 *          zeros and a subnormal. */
enum data { EXACT, RANDOM, SPECIAL, DATA_SETS };

static uint64_t seed = 0x9e3779b97f4a7c15ull;

/* FP16 of either sign, from 2^-7 up to 2 in magnitude. */
static uint16_t random_scale(void)
{
    return (uint16_t) ((vt_rand(&seed) & 0x9fff) | 0x2000);
}

static uint16_t row_scale(enum data data, unsigned block, unsigned row)
{
    /* 1, inf, signaling NaN, quiet NaN, least subnormal, -1.02, 0, -0 */
    static const uint16_t special[8] = {
        0x3c00, 0x7c00, 0x7d01, 0x7e02, 0x0001, 0xbc13, 0x0000, 0x8000};

    if (data == EXACT)
        return 0x3800; /* 0.5 */
    if (data == SPECIAL)
        return special[(block + row) % 8];
    return random_scale();
}

static uint16_t activation_scale(enum data data, unsigned block)
{
    if (data == EXACT)
        return 0x4000; /* 2 */
    if (data == SPECIAL && block == 0)
        return 0; /* invalid with an infinite row scale */
    return random_scale();
}

/* Fill weights and activations in the layout of q4_kernels.h. */
static void make_inputs(struct shape shape, enum data data)
{
    const unsigned blocks = shape.columns / Q4_BLOCK;
    uint8_t *w = weights;
    uint8_t *x = activations;

    for (unsigned tile = 0; tile < shape.rows / Q4_TILE; tile++) {
        /* EXACT: all weights are -8 in even rows and 7 in odd rows. */
        for (unsigned i = 0; i < blocks * Q4_WEIGHT_BYTES; i += 8, w += 8)
            *(uint64_t *) w = data == EXACT ? 0x7f7f7f7f80808080ull : vt_rand(&seed);
        for (unsigned b = 0; b < blocks; b++)
            for (unsigned row = 0; row < Q4_TILE; row++, w += 2)
                *(uint16_t *) w = row_scale(data, b, row);
    }
    for (unsigned b = 0; b < blocks; b++, x += Q4_ACTIVATION_BYTES) {
        const uint8_t extreme = b % 2 ? 0x7f : 0x80;
        *(uint16_t *) x = activation_scale(data, b);
        for (unsigned i = 0; i < Q4_BLOCK; i++)
            x[2 + i] = data == EXACT ? extreme : (uint8_t) vt_rand(&seed);
    }
    if (kernel_activations == panel_activations) {
        uint8_t *words = panel_activations;
        uint8_t *scales = words + blocks * Q4_BLOCK;
        const uint8_t *raw = activations;
        for (unsigned b = 0; b < blocks; b++, raw += Q4_ACTIVATION_BYTES) {
            memcpy(words + b * Q4_BLOCK, raw + 2, Q4_BLOCK);
            memcpy(scales + b * 2, raw, 2);
        }
    }
}

/* Integer dot product of each row with each block. */
static void reference_dots(struct shape shape)
{
    const unsigned blocks = shape.columns / Q4_BLOCK;
    int32_t *dot = dots;

    for (unsigned row = 0; row < shape.rows; row++) {
        const uint8_t *tile = weights + row / Q4_TILE * blocks * Q4_TILE_BLOCK_BYTES;
        for (unsigned b = 0; b < blocks; b++) {
            const int8_t *w = (const int8_t *) tile + b * Q4_WEIGHT_BYTES + row % Q4_TILE * 4;
            const int8_t *x = (const int8_t *) activations + b * Q4_ACTIVATION_BYTES + 2;
            int32_t sum = 0;
            for (unsigned i = 0; i < 16; i++) {
                const int pair = w[i / 4 * Q4_PANEL_BYTES + i % 4];
                sum += ((pair & 15) - 8) * x[i] + (pair >> 4) * x[16 + i];
            }
            *dot++ = sum;
        }
    }
}

/* FP32 words in rounding mode rm. Returns the FP flags. */
static unsigned reference_words(struct shape shape, unsigned rm)
{
    const unsigned blocks = shape.columns / Q4_BLOCK;
    const int32_t *dot = dots;

    VT_CSR_WRITE(fcsr, rm << 5);
    for (unsigned row = 0; row < shape.rows; row++) {
        const uint8_t *tile = weights + row / Q4_TILE * blocks * Q4_TILE_BLOCK_BYTES;
        const uint8_t *scales = tile + blocks * Q4_WEIGHT_BYTES;
        float sum = 0.0f;
        for (unsigned b = 0; b < blocks; b++) {
            /* Index from the base: a pointer advanced once per block would end
             * up past the end of the weights. */
            const uint8_t *scale = scales + (b * Q4_TILE + row % Q4_TILE) * 2;
            const uint8_t *x = activations + b * Q4_ACTIVATION_BYTES;
            /* The compiler must not fold, contract or move this arithmetic. */
            __asm__ volatile("flh      ft0, 0(%1)\n"
                             "flh      ft1, 0(%2)\n"
                             "fcvt.s.h ft0, ft0\n"
                             "fcvt.s.h ft1, ft1\n"
                             "fmul.s   ft0, ft0, ft1\n"
                             "fcvt.s.w ft1, %3\n"
                             "fmadd.s  %0, ft1, ft0, %0\n"
                             : "+f"(sum)
                             : "r"(scale), "r"(x), "r"(*dot++)
                             : "ft0", "ft1", "memory");
        }
        *(float *) &expected[row] = sum;
    }
    return (unsigned) VT_CSR_READ(fflags);
}

static void clear_output(void)
{
    uint32_t *const words = output;

    for (unsigned i = 0; i < OUTPUT_WORDS; i++)
        words[i] = GUARD;
}

static inline void run_kernel(unsigned kernel, struct shape shape)
{
    kernels[kernel].run(shape.columns,
                        (float *) &output[GUARD_WORDS],
                        0,
                        weights,
                        kernel_activations,
                        1,
                        shape.rows);
}

static void check_words(unsigned kernel, struct shape shape)
{
    const uint32_t *const words = output + GUARD_WORDS;

    for (unsigned row = 0; row < shape.rows; row++)
        VT_EQ(words[row], expected[row], kernels[kernel].name);
    for (unsigned i = 0; i < GUARD_WORDS; i++) {
        VT_EQ(output[i], GUARD, "word before the output");
        VT_EQ(words[shape.rows + i], GUARD, "word after the output");
    }
}

/* Run one kernel and compare all its results with the reference. */
static void
check_kernel(unsigned kernel, struct shape shape, unsigned rm, unsigned flags, unsigned vcsr)
{
    const unsigned failures = vt_failures;

    clear_output();
    /* Nothing here can raise DZ. The kernel must leave it set. */
    VT_CSR_WRITE(fcsr, rm << 5 | FLAG_DZ);
    VT_CSR_WRITE(vcsr, vcsr);
    run_kernel(kernel, shape);
    VT_EQ(VT_CSR_READ(fcsr), rm << 5 | FLAG_DZ | flags, "fcsr");
    VT_EQ(VT_CSR_READ(vcsr), vcsr, "vcsr");
    VT_EQ(VT_CSR_READ(vstart), 0, "vstart");
    check_words(kernel, shape);
    if (vt_failures != failures) {
        vt_puts("  in ");
        vt_puts(kernels[kernel].name);
        vt_puts(" columns=");
        vt_dec(shape.columns);
        vt_puts(" rows=");
        vt_dec(shape.rows);
        vt_puts(" frm=");
        vt_dec(rm);
        vt_puts("\r\n");
    }
}

static void check_edges(void)
{
    unsigned long seen = 0;
    unsigned vcsr_seen = 0;

    for (unsigned s = 0; s < sizeof edge_shapes / sizeof edge_shapes[0]; s++) {
        for (unsigned data = 0; data < DATA_SETS; data++) {
            make_inputs(edge_shapes[s], (enum data) data);
            reference_dots(edge_shapes[s]);
            for (unsigned rm = 0; rm < ROUNDING_MODES; rm++) {
                const unsigned flags = reference_words(edge_shapes[s], rm);
                /* Cover every vxrm and both initial vxsat values within the data sweep. */
                const unsigned vcsr = (data * ROUNDING_MODES + rm) & 7u;
                seen |= 1ul << flags;
                vcsr_seen |= 1u << vcsr;
                for (unsigned i = 0; i < kernel_count; i++)
                    check_kernel(i, edge_shapes[s], rm, flags, vcsr);
            }
        }
    }
    /* FP16 scales cannot overflow or underflow FP32, so these are all the flag
     * results there are. The data must reach each one. */
    VT_EQ(seen,
          1ul << 0 | 1ul << FLAG_NX | 1ul << FLAG_NV | 1ul << (FLAG_NV | FLAG_NX),
          "flag results reached");
    VT_EQ(vcsr_seen, 0xffu, "vcsr seeds reached");
}

static inline uint64_t read_cycles(void)
{
    uint64_t cycles;
    __asm__ volatile("fence iorw, iorw\n"
                     "rdcycle %0\n"
                     "fence iorw, iorw\n"
                     : "=r"(cycles)
                     :
                     : "memory");
    return cycles;
}

/* Cycles of two calls, after one call that warms the caches. */
#define TIMED_CALLS 2
static uint64_t time_kernel(unsigned kernel, struct shape shape)
{
    clear_output();
    run_kernel(kernel, shape);
    const uint64_t start = read_cycles();
    for (unsigned i = 0; i < TIMED_CALLS; i++)
        run_kernel(kernel, shape);
    return read_cycles() - start;
}

/* Whether FROST_Q4_KERNEL is a value this program knows. The Makefile accepts
 * only these. If another got through, select_kernel() would treat it as auto. */
static int known_selection(void)
{
    for (unsigned i = 0; i < kernel_count; i++)
        if (strcmp(FROST_Q4_KERNEL, kernels[i].name) == 0)
            return 1;
    return strcmp(FROST_Q4_KERNEL, "auto") == 0 || strcmp(FROST_Q4_KERNEL, "both") == 0;
}

/**
 * Return the requested kernel. With two kernels and auto or both, time them
 * on one tile and choose the faster one. FROST_DOT_FP_PAIR affects the
 * result and has no CSR setting to read.
 */
static unsigned select_kernel(void)
{
    uint64_t cycles[MAX_KERNELS];

    if (kernel_count == 1)
        return 0;
    for (unsigned i = 0; i < kernel_count; i++)
        if (strcmp(FROST_Q4_KERNEL, kernels[i].name) == 0)
            return i;

    make_inputs(probe_shape, RANDOM);
    /* The edge checks end in RMM. Time the probe in RNE, like the matrices. */
    VT_CSR_WRITE(frm, 0);
    vt_puts("AUTO");
    for (unsigned i = 0; i < kernel_count; i++) {
        cycles[i] = time_kernel(i, probe_shape);
        vt_putc(' ');
        vt_puts(kernels[i].name);
        vt_putc('=');
        vt_dec(cycles[i]);
    }
    vt_puts(" cyc\r\n");
    return cycles[DOT4_SPLIT] < cycles[DOT4_32] ? DOT4_SPLIT : DOT4_32;
}

static void report(unsigned kernel, struct shape shape, uint64_t cycles)
{
    const uint64_t units = (uint64_t) TIMED_CALLS * shape.columns * shape.rows / 512;
    const uint64_t tenths = (cycles * 10 + units / 2) / units;

    vt_puts("BENCH ");
    vt_puts(kernels[kernel].name);
    vt_puts(" rows=");
    vt_dec(shape.rows);
    vt_puts(" columns=");
    vt_dec(shape.columns);
    vt_puts(": ");
    vt_dec(cycles);
    vt_puts(" cyc (");
    vt_dec(tenths / 10);
    vt_putc('.');
    vt_dec(tenths % 10);
    vt_puts(" cyc/512 weights)\r\n");
}

/* Check each kernel for this width, then time the requested kernels. */
static void run_matrix(struct shape shape, unsigned selected)
{
    const int both = strcmp(FROST_Q4_KERNEL, "both") == 0;
    uint64_t cycles[MAX_KERNELS] = {0};

    make_inputs(shape, RANDOM);
    reference_dots(shape);
    const unsigned flags = reference_words(shape, 0);
    for (unsigned i = 0; i < kernel_count; i++)
        check_kernel(i, shape, 0, flags, 0);

    for (unsigned i = 0; i < kernel_count; i++) {
        if (!both && i != selected)
            continue;
        cycles[i] = time_kernel(i, shape);
        check_words(i, shape);
        report(i, shape, cycles[i]);
    }
    /* Either choice is fine when the two are within 1/16 of each other. */
    if (both && kernel_count > 1)
        VT_TRUE(cycles[selected] <= cycles[1 - selected] * 17 / 16, "auto picks the faster kernel");
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();

    vt_puts("vec_dot4_q4_bench VLEN=");
    unsigned long vlenb = vt_vlenb();
    vt_dec(vlenb * 8);
    vt_puts(" FROST_Q4_KERNEL=" FROST_Q4_KERNEL "\r\n");
    if (vlenb == 32) {
        kernels = kernels_256;
        kernel_count = MAX_KERNELS;
        kernel_activations = activations;
    } else if (vlenb == 64) {
        kernels = &kernel_512;
        kernel_count = 1;
        kernel_activations = panel_activations;
    } else {
        vt_puts("Requires VLEN 256 or 512\r\n<<FAIL>>\r\n");
        return 1;
    }
    if (!known_selection()) {
        vt_puts("FROST_Q4_KERNEL is unavailable at this vector length\r\n<<FAIL>>\r\n");
        return 1;
    }

    check_edges();
    const unsigned selected = select_kernel();
    vt_puts("KERNEL ");
    vt_puts(kernels[selected].name);
    vt_puts("\r\n");
    for (unsigned s = 0; s < sizeof timed_shapes / sizeof timed_shapes[0]; s++)
        run_matrix(timed_shapes[s], selected);

    VT_EQ(vt_trap_count, 0, "unexpected trap");
    return vt_finish("vec_dot4_q4_bench");
}
