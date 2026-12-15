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

/* Second, word-varying images for vec_integer_test and vec_fp_test.
 * Each program supplies its own instruction table and scalar move helpers. */
#ifndef VEC_IMAGE_H
#define VEC_IMAGE_H

#include "vec_test.h"
#ifndef VEC_VLEN
#define VEC_VLEN 256
#endif

#define OPV(f, m, a, b, t, d)                                                                      \
    (((uint32_t) (f) << 26) | ((m) << 25) | ((a) << 20) | ((b) << 15) | ((t) << 12) | ((d) << 7) | \
     0x57)

#define IMAGE_WORDS (VEC_VLEN / 64)

struct image {
    uint64_t mask[IMAGE_WORDS];
    uint64_t vs2[2 * IMAGE_WORDS];
    uint64_t vs1[2 * IMAGE_WORDS];
    uint64_t old[2 * IMAGE_WORDS];
    uint64_t want[2 * IMAGE_WORDS];
};

static void put_lane(uint64_t *words, unsigned i, unsigned width, uint64_t value)
{
    unsigned bit = i * width;
    unsigned shift = bit % 64;
    uint64_t mask = UINT64_MAX >> (64 - width);
    words[bit / 64] = (words[bit / 64] & ~(mask << shift)) | ((value & mask) << shift);
}

static int enabled(const struct image *image, unsigned i)
{
    return (image->mask[i / 64] >> (i % 64)) & 1;
}

/* Start from unrelated data for all sources, preserved lanes and guards.
 * At least the first two lanes are enabled even at e64,m1 and VLEN=128. */
static void init_image(struct image *image)
{
    for (unsigned w = 0; w < IMAGE_WORDS; w++)
        image->mask[w] = 0xb7b7b7b7b7b7b7b7ull ^ ((uint64_t) w << 32);
    for (unsigned w = 0; w < 2 * IMAGE_WORDS; w++) {
        image->vs2[w] = 0xd235a80c74be9156ull + w;
        image->vs1[w] = 0xb3874ec02169fa53ull + w;
        image->old[w] = image->want[w] = 0xace054b93d762155ull ^ (w * 0x736565645a3c96a5ull);
    }
}

static uint64_t guard_word(unsigned reg, unsigned word)
{
    return 0x9e3779b97f4a7c15ull * (reg * IMAGE_WORDS + word);
}

/* vslide1down.vx at e64,m1 inserts a distinct word at the high end.
 * IMAGE_WORDS insertions replace the entire register without vector memory. */
#define PUSH_WORD(reg, value)                                                                      \
    do {                                                                                           \
        register uint64_t a0 __asm__("a0") = (value);                                              \
        __asm__ volatile(".word %1" : : "r"(a0), "i"(OPV(0x0f, 1, reg, 10, 6, reg)) : "memory");   \
    } while (0)

static void load_image(const struct image *image, unsigned vd)
{
    for (unsigned w = 0; w < IMAGE_WORDS; w++) {
        PUSH_WORD(0, image->mask[w]);
        PUSH_WORD(8, image->vs2[w]);
        PUSH_WORD(9, image->vs2[IMAGE_WORDS + w]);
        PUSH_WORD(24, image->vs1[w]);
        PUSH_WORD(25, image->vs1[IMAGE_WORDS + w]);
        if (vd == 5) {
            PUSH_WORD(3, image->vs1[w]);
            PUSH_WORD(4, guard_word(4, w));
            PUSH_WORD(5, image->old[w]);
            PUSH_WORD(6, image->old[IMAGE_WORDS + w]);
            PUSH_WORD(7, guard_word(7, w));
        } else {
            PUSH_WORD(15, guard_word(15, w));
            PUSH_WORD(16, image->old[w]);
            PUSH_WORD(17, image->old[IMAGE_WORDS + w]);
            PUSH_WORD(18, guard_word(18, w));
        }
    }
}
#undef PUSH_WORD

/* Extract at e64,m1. Only changes inside the destination count. Check
 * the adjacent registers and, for m1, the unused second register too. */
static int check_image(const struct image *image,
                       unsigned vd,
                       unsigned regs,
                       const char *name,
                       uint64_t (*read_word)(unsigned))
{
    int changed = 0;
    for (unsigned w = 0; w < 2 * IMAGE_WORDS; w++) {
        if (w < regs * IMAGE_WORDS)
            changed |= image->want[w] != image->old[w];
        VT_EQ(read_word(vd + w / IMAGE_WORDS), image->want[w], name);
    }
    for (unsigned w = 0; w < IMAGE_WORDS; w++) {
        VT_EQ(read_word(vd - 1), guard_word(vd - 1, w), "lower guard");
        VT_EQ(read_word(vd + 2), guard_word(vd + 2, w), "upper guard");
    }
    VT_EQ(vt_trap_count, 0, "second image executes without traps");
    VT_TRUE(changed, "second image distinguishes skipped work");
    return changed;
}

#endif
