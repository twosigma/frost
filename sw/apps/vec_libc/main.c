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

#include "../../lib/include/rvv_string.h"
#include "vec_test.h"
#include <stddef.h>
#include <stdint.h>

#define COUNT(x) (sizeof(x) / sizeof(*(x)))

static uint8_t buf1[8704] __attribute__((aligned(4096)));
static uint8_t buf2[8704] __attribute__((aligned(4096)));
#ifdef VT_SPIKE
static const unsigned sizes[] = {
    0,   1,   2,   3,   4,   5,   6,   7,   8,   9,   15,  16,   17,   23,   24,   25,   31,  32,
    33,  63,  64,  65,  79,  80,  87,  88,  89,  95,  127, 128,  129,  175,  191,  192,  239, 240,
    255, 256, 257, 319, 320, 321, 383, 384, 511, 512, 513, 1023, 1024, 2048, 4095, 4096,
};
#else
// Keep a small page-boundary sweep in the timed image.
static const unsigned sizes[] = {0, 1, 2, 4, 7, 8, 16, 23, 24, 32, 64, 129, 257, 513};
#endif

static void check_pair(uint8_t *a, uint8_t *b, size_t n)
{
    const char *x = (const char *) a;
    const char *y = (const char *) b;
    memset(a, 'b', n);
    memset(b, 'b', n);
    a[n] = b[n] = 0;
    VT_EQ(rvv_strlen(x), n, "length");
    VT_EQ(rvv_strnlen(x, n + 10), n, "length until NUL");
    VT_EQ(rvv_strnlen(x, n / 2), n / 2, "short bound");
    VT_EQ(rvv_strcmp(x, y), 0, "equal");
    VT_EQ(rvv_strncmp(y, x, n + 10), 0, "equal, long bound");
    VT_EQ(rvv_strncmp(x, y, n), 0, "equal, exact bound");
    VT_EQ(rvv_strchr(x, 0x100), a + n, "search NUL");
    VT_EQ(rvv_strchr(x, 'a'), 0, "character missing");
    VT_EQ(rvv_memchr(a, 0, n), 0, "search excludes NUL");
    VT_EQ(rvv_memrchr(a, 0, n), 0, "reverse excludes NUL");
    VT_EQ(rvv_memchr(a, 0, n + 1), a + n, "search includes NUL");
    VT_EQ(rvv_memrchr(a, 0, n + 1), a + n, "reverse includes NUL");
    VT_EQ(rvv_strstr(x, ""), a, "empty needle");
    VT_EQ(rvv_strstr(x, "xy"), 0, "missing substring");
    if (!n)
        return;
    a[n - 1] = 0xe1;
    VT_TRUE(rvv_strcmp(x, y) > 0, "unsigned high byte");
    VT_TRUE(rvv_strcmp(y, x) < 0, "reversed order");
    VT_EQ(rvv_strncmp(x, y, n - 1), 0, "mismatch excluded");
    VT_TRUE(rvv_strncmp(y, x, n) < 0, "mismatch included");
    VT_EQ(rvv_strchr(x, -31), a + n - 1, "negative search");
    VT_EQ(rvv_strstr(x, "\xe1"), a + n - 1, "last byte");
    VT_EQ(rvv_strstr(x, "\xe1\x61"), 0, "overlong needle");
    a[n / 3] = 0xe1;
    VT_EQ(rvv_memchr(a, -31, n), a + n / 3, "first match");
    VT_EQ(rvv_memrchr(a, 0x1e1, n), a + n - 1, "last match");
    if (n >= 8) {
        a[n - 2] = 0xf1;
        VT_EQ(rvv_strstr(x, "bb\xf1\xe1"), a + n - 4, "repeated leading byte");
        b[n / 3] = a[n / 3] = 0;
        VT_EQ(rvv_strchr(x, 0xf1), 0, "character after NUL");
        VT_EQ(rvv_memchr(a, 0xf1, n), a + n - 2, "bounded character after NUL");
        VT_EQ(rvv_strstr(x, "\xf1"), 0, "substring after NUL");
        VT_EQ(rvv_strcmp(x, y), 0, "mismatch after NUL");
        VT_EQ(rvv_strncmp(x, y, n), 0, "bounded mismatch after NUL");
    }
    a[0] = 0;
    VT_TRUE(rvv_strcmp(x, y) < 0, "left terminates first");
    VT_TRUE(rvv_strcmp(y, x) > 0, "right terminates first");
}

static void transfers(uint8_t *p, uint8_t *q, size_t n)
{
    for (size_t i = 0; i < n; i++)
        q[i] = (uint8_t) (17 * i + 11);
    p[-1] = p[n] = 0x5a;
    VT_EQ(rvv_memset(p, -32, n), p, "fill return");
    size_t j = 0;
    while (j < n && p[j] == 0xe0)
        j++;
    VT_EQ(j, n, "fill bytes");
    VT_EQ(rvv_memcpy(p, q, n), p, "copy return");
    VT_EQ(memcmp(p, q, n), 0, "copy bytes");
    VT_EQ(rvv_memcmp(q, p, n), 0, "compare equal");
    if (n) {
        p[n - 1] ^= 0xff;
        VT_TRUE((rvv_memcmp(p, q, n) < 0) == (p[n - 1] < q[n - 1]) && rvv_memcmp(p, q, n) != 0,
                "compare order");
    }
    VT_EQ(rvv_memmove(p, q, n), p, "move return");
    VT_EQ(memcmp(p, q, n), 0, "move bytes");
    VT_TRUE(p[-1] == 0x5a && p[n] == 0x5a, "transfer guards");
}

// Only the preceding byte of the destination is addressable as a guard.
// The next byte is already off the end of the final mapped page.
static void guard_destination(uint8_t *end, size_t n)
{
    uint8_t *p = end - n;
    p[-1] = 0x7a;
    for (size_t i = 0; i < n; ++i)
        buf1[i] = (uint8_t) (101 * i + 23);
    VT_EQ(rvv_memset(p, 0x1a5, n), p, "page fill return");
    size_t i = 0;
    while (i < n && p[i] == 0xa5)
        ++i;
    VT_EQ(i, n, "page fill");
    VT_EQ(rvv_memcpy(p, buf1, n), p, "page copy return");
    VT_EQ(memcmp(p, buf1, n), 0, "page copy");
    VT_EQ(rvv_memmove(p, buf1, n), p, "page move return");
    VT_EQ(memcmp(p, buf1, n), 0, "page move");
    VT_EQ(p[-1], 0x7a, "page guard");
    VT_EQ(rvv_memmove(p, p, n), p, "self move");
}

#ifndef VT_SPIKE
#include "timing.inc"
#endif

int main(void)
{
    vt_enable_vector();
    vt_trap_install();
    uint8_t *end = (uint8_t *) VT_FF_END;
    VT_EQ(rvv_strncmp((char *) end, (char *) end, 0), 0, "zero limit at unmapped address");
    VT_EQ(rvv_strnlen((char *) end, 0), 0, "zero length at unmapped address");
    VT_EQ(rvv_memchr(end, 'x', 0), 0, "zero forward search");
    VT_EQ(rvv_memrchr(end, 'x', 0), 0, "zero reverse search");
    VT_EQ(rvv_memcmp(end, end, 0), 0, "zero compare");
    // The bound permits a full vector, but only one string has room.
    // A common NUL in its last accessible byte must terminate the scan.
    char *last = (char *) end - 9;
    char *other = (char *) buf1 + 32;
    memset(last, 'a', 8);
    memset(other, 'a', 8);
    last[8] = other[8] = 0;
    VT_EQ(rvv_strncmp(other, last, 64), 0, "right page boundary");
    VT_EQ(rvv_strncmp(last, other, 64), 0, "left page boundary");
    // A formatting precision can be much larger than the actual string.
    char *short_text = (char *) end - 8;
    short_text[0] = 'x';
    short_text[1] = 0;
    VT_EQ(rvv_strnlen(short_text, 0x7fffffff), 1, "large bound on short text");
    VT_EQ(vt_trap_count, 0, "page-boundary access");
    const char match[] = "aaaaab";
    VT_EQ(rvv_strstr(match, "aab"), match + 3, "overlap");
    VT_EQ(rvv_strstr("aaaaa", "aab"), 0, "overlapping miss");
#ifdef VT_SPIKE
    // Cover every pair of byte offsets, including incongruent words.
    for (unsigned s = 0; s < 64; s++) {
        for (unsigned d = 0; d < 64; d++) {
            size_t len = sizes[(s * 13 + d * 7) % COUNT(sizes)];
            uint8_t *x = buf1 + 3904 + s, *y = buf2 + 3904 + d;
            check_pair(x, y, len);
            transfers(x, y, len);
        }
        check_pair(end - 257 - s, buf2 + 64 + s, 256 + s);
        check_pair(buf1 + 128 + s, end - 513 - s, 512 + s);
    }
#endif
    for (unsigned i = 0; i < COUNT(sizes); i++) {
        unsigned n = sizes[i];
        check_pair(end - 1 - n, buf2 + 192, n);
        check_pair(buf1 + 193, end - 1 - n, n);
        transfers(buf1 + 128, end - n, n);
        guard_destination(end, n);
#ifdef VT_SPIKE
        const unsigned step = 1;
#else
        const unsigned step = 32;
#endif
        for (unsigned gap = 1; gap < 66; gap += step) {
            uint8_t *p = buf1 + 64 + gap;
            for (unsigned k = 0; k < n + gap; k++)
                p[k] = (uint8_t) (k * 51u + 3u);
            memcpy(buf2, p, n);
            VT_EQ(rvv_memmove(p + gap, p, n), p + gap, "backward return");
            VT_EQ(memcmp(buf2, p + gap, n), 0, "backward bytes");
            VT_EQ(rvv_memmove(p, p + gap, n), p, "forward return");
            VT_EQ(memcmp(buf2, p, n), 0, "forward bytes");
        }
    }
#ifndef VT_SPIKE
    time_calls();
#endif
    VT_EQ(vt_trap_count, 0, "no read outside page");
    return vt_finish("vec_libc");
}
