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
 * Vector memcpy, memmove, memset, memcmp, strlen, strchr and strcpy in the
 * style C libraries use (../vec_string/string_rvv.S), checked against scalar references
 * for every length 0..300 at several source and destination alignments,
 * with guard bytes around each destination. Strings also end at the last
 * byte of the last mapped page, exercising page-contained scalar probes and
 * fault-only-first vector loads. Prefix checks cover every offset through 80,
 * including misaligned and page-crossing starts.
 */

#include "../vec_string/string_rvv.h"
#include "vec_test.h"

/* Exercise the callable ABI entries as well as the shared inline front end. */
extern int memcmp_rvv_entry(const void *, const void *, size_t) __asm__("memcmp_rvv");
extern size_t strlen_rvv_entry(const char *) __asm__("strlen_rvv");
extern char *strchr_rvv_entry(const char *, int) __asm__("strchr_rvv");
extern char *strcpy_rvv_entry(char *, const char *) __asm__("strcpy_rvv");

#ifndef VEC_STRING_SECTION
#define VEC_STRING_SECTION 0
#endif
#ifndef VEC_STRING_FIRST
#define VEC_STRING_FIRST 0
#endif
#ifndef VEC_STRING_LAST
#define VEC_STRING_LAST 0xffffffffu
#endif
#ifndef VEC_STRING_PREFIX_OPS
#define VEC_STRING_PREFIX_OPS 7
#endif
#ifndef VEC_STRING_CMP_DIR
#define VEC_STRING_CMP_DIR 3
#endif
#ifndef VEC_STRING_PREFIX_SOURCES
#define VEC_STRING_PREFIX_SOURCES 7
#endif
#ifndef VEC_STRING_ALIGN_FIRST
#define VEC_STRING_ALIGN_FIRST 0
#endif
#ifndef VEC_STRING_ALIGN_LAST
#define VEC_STRING_ALIGN_LAST 7
#endif
#if VEC_STRING_SECTION < 0 || VEC_STRING_SECTION > 10 || VEC_STRING_FIRST > VEC_STRING_LAST
#error "invalid string test selection"
#endif
#if VEC_STRING_PREFIX_OPS < 1 || VEC_STRING_PREFIX_OPS > 7
#error "invalid prefix routine selection"
#endif
#if VEC_STRING_CMP_DIR < 1 || VEC_STRING_CMP_DIR > 3
#error "invalid comparison direction selection"
#endif
#if VEC_STRING_PREFIX_SOURCES < 1 || VEC_STRING_PREFIX_SOURCES > 7 ||                              \
    VEC_STRING_ALIGN_FIRST > VEC_STRING_ALIGN_LAST || VEC_STRING_ALIGN_LAST > 7
#error "invalid prefix source selection"
#endif

void *memcpy_rvv(void *dst, const void *src, size_t n);
/* The shared memcpy implementation uses e8/m8 for every strip. */
extern void *memcpy_m8_rvv(void *dst, const void *src, size_t n) __asm__("memcpy_rvv");
void *memmove_rvv(void *dst, const void *src, size_t n);
void *memset_rvv(void *dst, int c, size_t n);

/* Build with -DVT_QUICK to step through long lengths by 7. Every early
 * prefix and page-boundary case still runs at each byte position. */
#ifdef VT_QUICK
#define LSTEP 7
#else
#define LSTEP 1
#endif

#define BUF 1024
/* Keep every byte checked below; do not repeatedly fill unused buffer tails. */
#define MEMORY_CHECK_BYTES 400
#define COPY_CHECK_BYTES 700
#define COPY_SOURCE_BYTES 320
#define PREFIX_BUFFER_BYTES 160
static uint8_t a_[BUF + 64] __attribute__((aligned(64)));
static uint8_t b_[BUF + 64] __attribute__((aligned(64)));
static uint8_t ref[BUF + 64] __attribute__((aligned(64)));
static uint64_t seed = 0x9e3779b97f4a7c15ull;
static unsigned case_count;
static uint64_t case_signature;

static int selected_length(unsigned n)
{
    return n - VEC_STRING_FIRST <= VEC_STRING_LAST - VEC_STRING_FIRST;
}

/* Each case has the same data when run alone or with the other sections. */
static void string_case(unsigned section, unsigned n, unsigned variant)
{
    uint64_t key = ((uint64_t) section << 48) | ((uint64_t) n << 16) | variant;
    seed = 0x9e3779b97f4a7c15ull ^ key;
    case_count++;
#ifdef VEC_STRING_TRACE
    vt_puts("CASE ");
    vt_hex(key);
    vt_putc(10);
#endif
    key = (key ^ (key >> 30)) * 0xbf58476d1ce4e5b9ull;
    key = (key ^ (key >> 27)) * 0x94d049bb133111ebull;
    case_signature += key ^ (key >> 31);
}

static uint64_t string_cycles(void)
{
#ifdef VT_SPIKE
    return 0;
#else
    uint64_t cycles;
    __asm__ volatile("fence rw,rw; rdcycle %0" : "=r"(cycles) : : "memory");
    return cycles;
#endif
}

static void run_section(const char *name, void (*run)(void))
{
    vt_puts("BEGIN ");
    vt_puts(name);
    vt_puts(" first=");
    vt_dec(VEC_STRING_FIRST);
    vt_puts(" last=");
    vt_dec(VEC_STRING_LAST);
    vt_putc(10);
    unsigned checks = vt_checks;
    uint64_t start = string_cycles();
    run();
    uint64_t end = string_cycles();
    vt_puts("SECTION ");
    vt_puts(name);
    vt_puts(" cycles=");
    vt_dec(end - start);
    vt_puts(" checks=");
    vt_dec(vt_checks - checks);
    vt_puts(" cases=");
    vt_dec(case_count);
    vt_puts(" signature=");
    vt_hex(case_signature);
    vt_putc(10);
    case_count = 0;
    case_signature = 0;
}

static void fill_random(uint8_t *p, size_t n)
{
    for (size_t i = 0; i < n; i++)
        p[i] = (uint8_t) vt_rand(&seed);
}

/* The full-buffer checks start at aligned array bases. Compare complete
 * scalar words, then only the remaining bytes, including the copy guards. */
static int buffer_mismatch(const uint8_t *actual, size_t n)
{
    typedef uint64_t __attribute__((may_alias)) word_t;
    size_t i = 0;
    for (; n - i >= sizeof(word_t); i += sizeof(word_t))
        if (*(const word_t *) (actual + i) != *(const word_t *) (ref + i))
            return 1;
    for (; i < n; i++)
        if (actual[i] != ref[i])
            return 1;
    return 0;
}

#if defined(VT_SPIKE) && VEC_STRING_SECTION == 0
/* Challenge both the word loop and the partial final word independently of
 * the vector routines. A change just outside the checked span must pass. */
static void test_buffer_mismatch(void)
{
    static const size_t sizes[] = {MEMORY_CHECK_BYTES, COPY_CHECK_BYTES, sizeof b_};
    memset(ref, 0x55, sizeof ref);
    memcpy(b_, ref, sizeof b_);
    for (size_t i = 0; i < sizeof sizes / sizeof sizes[0]; i++) {
        size_t n = sizes[i];
        for (size_t j = 0; j < n; j++) {
            b_[j] ^= 0x80;
            VT_TRUE(buffer_mismatch(b_, n), "changed guard byte");
            b_[j] ^= 0x80;
        }
        if (n < sizeof b_)
            b_[n] ^= 0x80;
        VT_EQ(buffer_mismatch(b_, n), 0, "unchanged guard region");
        if (n < sizeof b_)
            b_[n] ^= 0x80;
    }
}
#endif

static void test_memcpy(void)
{
    for (unsigned n = 0; n <= 300; n += LSTEP) {
        if (!selected_length(n))
            continue;
        for (unsigned sa = 0; sa < 4; sa++) {
            string_case(1, n, sa);
            unsigned da = (sa * 3 + 1) & 7;
            fill_random(a_, COPY_SOURCE_BYTES);
            memset(b_, 0x55, COPY_CHECK_BYTES);
            memcpy(ref, b_, COPY_CHECK_BYTES);
            memcpy(ref + 16 + da, a_ + 16 + sa, n);
            void *r = memcpy_rvv(b_ + 16 + da, a_ + 16 + sa, n);
            VT_EQ(r, b_ + 16 + da, "memcpy return");
            VT_EQ(buffer_mismatch(b_, COPY_CHECK_BYTES), 0, "memcpy contents and guards");
            memset(b_, 0x55, COPY_CHECK_BYTES);
            r = memcpy_m8_rvv(b_ + 16 + da, a_ + 16 + sa, n);
            VT_EQ(r, b_ + 16 + da, "explicit m8 memcpy return");
            VT_EQ(
                buffer_mismatch(b_, COPY_CHECK_BYTES), 0, "explicit m8 memcpy contents and guards");
        }
    }
}

/* Check aligned copies at each width, including a multi-strip tail. */
static void test_aligned_word_copies(void)
{
    static const unsigned sizes[] = {0, 8, 16, 24, 64, 72, 128, 136, 256, 264, 512, 520, 1024};
    for (unsigned i = 0; i < sizeof sizes / sizeof sizes[0]; i++) {
        unsigned n = sizes[i];
        if (!selected_length(n))
            continue;
        string_case(2, n, 0);
        fill_random(a_, sizeof a_);
        memset(b_, 0x55, sizeof b_);
        memcpy(ref, b_, sizeof b_);
        memcpy(ref + 16, a_ + 16, n);
        VT_EQ(memcpy_rvv(b_ + 16, a_ + 16, n), b_ + 16, "aligned memcpy return");
        VT_EQ(buffer_mismatch(b_, sizeof b_), 0, "aligned memcpy bytes and guards");
        memset(b_, 0x55, sizeof b_);
        VT_EQ(memcpy_m8_rvv(b_ + 16, a_ + 16, n), b_ + 16, "aligned m8 memcpy return");
        VT_EQ(buffer_mismatch(b_, sizeof b_), 0, "aligned m8 memcpy bytes and guards");
    }
}

static void test_memmove(void)
{
    /* Every overlap: dst below src, equal, above src, by up to 70 bytes. */
    static const int deltas[] = {-70, -57, -44, -31, -18, -13, -5, -3, -2, -1, 0,
                                 1,   2,   3,   5,   13,  18,  31, 44, 57, 70};
    /* Include the scalar/vector boundary at every displacement. */
    static const unsigned sizes[] = {
        0,  1,   2,   3,   4,   5,   6,   7,   8,   9,   10,  11,  12,  13,  14, 15, 16,
        17, 18,  19,  20,  27,  34,  41,  48,  55,  62,  63,  64,  65,  69,  76, 83, 90,
        97, 104, 111, 118, 125, 132, 139, 146, 153, 160, 167, 174, 181, 188, 195};
    for (unsigned ni = 0; ni < sizeof sizes / sizeof sizes[0]; ni++) {
        unsigned n = sizes[ni];
        if (!selected_length(n))
            continue;
        for (unsigned di = 0; di < sizeof deltas / sizeof deltas[0]; di++) {
            string_case(3, n, di);
            int delta = deltas[di];
            fill_random(a_, MEMORY_CHECK_BYTES);
            memcpy(ref, a_, MEMORY_CHECK_BYTES);
            uint8_t *s = a_ + 100;
            uint8_t *d = a_ + 100 + delta;
            /* Reference through a temporary. */
            memcpy(b_, s, n);
            memcpy(ref + 100 + delta, b_, n);
            void *result = memmove_rvv(d, s, n);
            int mismatch = buffer_mismatch(a_, MEMORY_CHECK_BYTES);
            VT_TRUE(result == d && mismatch == 0, "memmove overlap and return");
        }
    }
}

static void test_memset(void)
{
    static const int values[] = {0x00, 0xff, 0x80, 0x7f, 0x1a7, 0x1a5, -1};
    for (unsigned n = 0; n <= 300; n += LSTEP) {
        if (!selected_length(n))
            continue;
        unsigned off = n & 7;
        for (unsigned vi = 0; vi < sizeof values / sizeof values[0]; vi++) {
            string_case(4, n, vi);
            int value = values[vi];
            memset(b_, 0x11, MEMORY_CHECK_BYTES);
            memcpy(ref, b_, MEMORY_CHECK_BYTES);
            for (unsigned i = 0; i < n; i++)
                ref[16 + off + i] = (uint8_t) value;
            void *r = memset_rvv(b_ + 16 + off, value, n);
            VT_EQ(r, b_ + 16 + off, "memset return");
            VT_EQ(buffer_mismatch(b_, MEMORY_CHECK_BYTES), 0, "memset contents and guards");
        }
    }
}

static int ref_memcmp(const uint8_t *x, const uint8_t *y, size_t n)
{
    for (size_t i = 0; i < n; i++)
        if (x[i] != y[i])
            return x[i] - y[i];
    return 0;
}

static void test_memcmp(void)
{
    seed = 0x9e3779b97f4a7c15ull ^ (5ull << 48);
    fill_random(a_, sizeof a_);
    for (unsigned n = 0; n <= 300; n += (n < 80 ? 1 : 11)) {
        if (!selected_length(n))
            continue;
        string_case(5, n, 0);
        memcpy(b_, a_, sizeof b_);
        VT_EQ(memcmp_rvv(a_ + 3, b_ + 3, n), 0, "memcmp equal");
        for (unsigned pos = 0; pos < n; pos += (n < 40 ? 1 : 17)) {
            b_[3 + pos] ^= (uint8_t) (1 + pos % 200);
            int want = ref_memcmp(a_ + 3, b_ + 3, n);
            VT_EQ(memcmp_rvv(a_ + 3, b_ + 3, n), (unsigned long) (long) want, "memcmp differs");
            b_[3 + pos] ^= (uint8_t) (1 + pos % 200);
        }
    }
}

static void make_string(uint8_t *p, size_t len)
{
    for (size_t i = 0; i < len; i++)
        p[i] = (uint8_t) (1 + vt_rand(&seed) % 255);
    p[len] = 0;
}

static void test_strings(void)
{
    for (unsigned len = 0; len <= 300; len += LSTEP) {
        if (!selected_length(len))
            continue;
        for (unsigned off = 0; off < 3; off++) {
            string_case(6, len, off);
            uint8_t *s = a_ + 8 + off * 5;
            make_string(s, len);
            VT_EQ(strlen_rvv((char *) s), len, "strlen");
            /* strchr: a byte inside, a byte after the NUL's position, NUL itself. */
            if (len) {
                unsigned pos = (unsigned) (vt_rand(&seed) % len);
                uint8_t c = s[pos];
                char *first = 0;
                for (unsigned i = 0; i < len; i++)
                    if (s[i] == c) {
                        first = (char *) s + i;
                        break;
                    }
                VT_EQ(strchr_rvv((char *) s, c), first, "strchr hit");
            }
            VT_EQ(strchr_rvv((char *) s, 0), s + len, "strchr NUL");
            /* A byte that is not in the string. */
            uint8_t absent = 0;
            for (unsigned c = 1; c < 256 && !absent; c++) {
                int present = 0;
                for (unsigned i = 0; i < len; i++)
                    present |= s[i] == c;
                if (!present)
                    absent = (uint8_t) c;
            }
            if (absent)
                VT_EQ(strchr_rvv((char *) s, absent), 0, "strchr miss");
            /* strcpy with guards. */
            memset(b_, 0x77, MEMORY_CHECK_BYTES);
            memcpy(ref, b_, MEMORY_CHECK_BYTES);
            memcpy(ref + 24 + off, s, len + 1);
            char *r = strcpy_rvv((char *) b_ + 24 + off, (char *) s);
            VT_EQ(r, b_ + 24 + off, "strcpy return");
            VT_EQ(buffer_mismatch(b_, MEMORY_CHECK_BYTES), 0, "strcpy contents and guards");
        }
    }
}

/* The NUL is the last byte of the last mapped page: a plain vle8 over-read
 * would fault; fault-only-first must not. */
static void test_page_end(void)
{
    uint8_t *end = (uint8_t *) VT_FF_END;
    for (unsigned len = 0; len <= 200; len += LSTEP) {
        if (!selected_length(len))
            continue;
        string_case(7, len, 0);
        uint8_t *s = end - (len + 1);
        make_string(s, len);
        VT_EQ(strlen_rvv((char *) s), len, "strlen at the page end");
        VT_EQ(strchr_rvv((char *) s, 0), s + len, "strchr NUL at the page end");
        memset(b_, 0x33, sizeof b_);
        char *result = strcpy_rvv((char *) b_ + 8, (char *) s);
        int mismatch = memcmp(b_ + 8, s, len + 1);
        VT_TRUE(result == (char *) b_ + 8 && mismatch == 0, "strcpy at the page end and return");
        VT_EQ(b_[8 + len + 1], 0x33, "strcpy guard at the page end");
    }
    VT_EQ(vt_trap_count, 0, "no trap from string over-reads");
}

/* Check every early position through 80 and the bounded first vector chunk. The source straddles a
 * mapped 4-KiB boundary, then ends at the last mapped byte in a separate pass. No zero-length
 * memory operation may access the unmapped address itself. */
static void test_prefix_boundaries(void)
{
    uint8_t *end = (uint8_t *) VT_FF_END;
    if (selected_length(0) && (VEC_STRING_PREFIX_SOURCES & 1) && VEC_STRING_ALIGN_FIRST == 0) {
        if (VEC_STRING_PREFIX_OPS & 2) {
            string_case(8, 0, 56);
            VT_EQ(memcpy_rvv(b_, end, 0), b_, "memcpy zero at unmapped source");
            VT_EQ(memcpy_m8_rvv(b_, end, 0), b_, "explicit m8 memcpy zero at unmapped source");
            VT_EQ(memmove_rvv(end, end, 0), end, "memmove zero at unmapped address");
            VT_EQ(memset_rvv(end, 1, 0), end, "memset zero at unmapped address");
        }
        if ((VEC_STRING_PREFIX_OPS & 4) && (VEC_STRING_CMP_DIR & 1)) {
            string_case(8, 0, 88);
            VT_EQ(memcmp_rvv(end, end, 0), 0, "memcmp zero at unmapped address");
        }
    }
    for (unsigned off = VEC_STRING_ALIGN_FIRST; off <= VEC_STRING_ALIGN_LAST; off++) {
        for (unsigned len = 0; len <= 80; len++) {
            if (!selected_length(len))
                continue;
            uint8_t *starts[] = {a_ + 8 + off, end - 4096 - off - 1, end - len - 1};
            for (unsigned k = 0; k < 3; k++) {
                if (!(VEC_STRING_PREFIX_SOURCES & (1u << k)))
                    continue;
                uint8_t *src = starts[k];
                memset(src, 0xa5, len);
                src[len] = 0;
                if (VEC_STRING_PREFIX_OPS & 1) {
                    string_case(8, len, off * 3 + k);
                    VT_EQ(strlen_rvv((char *) src), len, "prefix strlen");
                    VT_EQ(
                        strchr_rvv((char *) src, 0x100), src + len, "prefix strchr NUL conversion");
                    VT_EQ(strchr_rvv((char *) src, -91),
                          len ? src : 0,
                          "prefix strchr unsigned byte");
                    VT_EQ(strchr_rvv((char *) src, 1), 0, "prefix strchr miss");
                    memset(b_, 0x37, PREFIX_BUFFER_BYTES);
                    VT_EQ(strcpy_rvv((char *) b_ + 8 + off, (char *) src),
                          b_ + 8 + off,
                          "prefix strcpy return");
                    VT_EQ(memcmp(b_ + 8 + off, src, len + 1), 0, "prefix strcpy bytes");
                    VT_EQ(b_[7 + off], 0x37, "prefix strcpy head guard");
                    VT_EQ(b_[9 + off + len], 0x37, "prefix strcpy tail guard");
                }
                if (VEC_STRING_PREFIX_OPS & 2) {
                    string_case(8, len, 32 + off * 3 + k);
                    memset(b_, 0x37, PREFIX_BUFFER_BYTES);
                    VT_EQ(memcpy_rvv(b_ + 8 + off, src, len), b_ + 8 + off, "prefix memcpy return");
                    VT_EQ(memcmp(b_ + 8 + off, src, len), 0, "prefix memcpy bytes");
                    VT_EQ(b_[7 + off], 0x37, "prefix memcpy head guard");
                    VT_EQ(b_[8 + off + len], 0x37, "prefix memcpy tail guard");
                    VT_EQ(
                        memset_rvv(b_ + 8 + off, 0x1a5, len), b_ + 8 + off, "prefix memset return");
                    for (unsigned j = 0; j < len; j++)
                        VT_EQ(b_[8 + off + j], 0xa5, "prefix memset byte");
                    VT_EQ(b_[7 + off], 0x37, "prefix memset head guard");
                    VT_EQ(b_[8 + off + len], 0x37, "prefix memset tail guard");
                }
                if (VEC_STRING_PREFIX_OPS & 1) {
                    for (unsigned pos = 0; pos < len; pos++) {
                        src[pos] = 0x80;
                        VT_EQ(strchr_rvv((char *) src, 0x180), src + pos, "every early strchr hit");
                        src[pos] = 0xa5;
                    }
                }
                if (VEC_STRING_PREFIX_OPS & 4) {
                    if (VEC_STRING_CMP_DIR & 1)
                        string_case(8, len, 64 + off * 3 + k);
                    if (VEC_STRING_CMP_DIR & 2)
                        string_case(8, len, 96 + off * 3 + k);
                    memset(b_, 0x37, PREFIX_BUFFER_BYTES);
                    memcpy(b_ + 64 + off, src, len + 1);
                    if (VEC_STRING_CMP_DIR & 1)
                        VT_EQ(memcmp_rvv(src, b_ + 64 + off, len + 1), 0, "prefix memcmp equal");
                    for (unsigned pos = 0; pos <= len; pos++) {
                        b_[64 + off + pos] ^= 0xff;
                        /* Only pos differs: all earlier bytes still equal the source. */
                        int want = (int) src[pos] - (int) b_[64 + off + pos];
                        if (VEC_STRING_CMP_DIR & 1)
                            VT_EQ((long) memcmp_rvv(src, b_ + 64 + off, len + 1),
                                  (long) want,
                                  "every early memcmp mismatch");
                        if (VEC_STRING_CMP_DIR & 2)
                            VT_EQ((long) memcmp_rvv(b_ + 64 + off, src, len + 1),
                                  -(long) want,
                                  "every early reverse memcmp mismatch");
                        b_[64 + off + pos] ^= 0xff;
                    }
                }
            }
        }
    }
    VT_EQ(vt_trap_count, 0, "no prefix or page-crossing traps");
}

/* Keep both sides near separate mapped page boundaries. The reference
 * simulator reserves the top 64 KiB for these accesses, away from its stack. */
static void test_page_crossing_destinations(void)
{
    uint8_t *end = (uint8_t *) VT_FF_END;
    for (unsigned off = 0; off < 8; off++) {
        for (unsigned len = 0; len <= 80; len++) {
            if (!selected_length(len))
                continue;
            string_case(9, len, off);
            uint8_t *src = end - 4096 - off - 1;
            uint8_t *dst = end - 8192 - ((3 * off) & 7) - 1;
            memset(src, 0xa5, len);
            src[len] = 0;
            memset(dst - 1, 0x37, len + 3);
            VT_EQ(strcpy_rvv((char *) dst, (char *) src), dst, "page-crossing strcpy return");
            VT_EQ(memcmp(dst, src, len + 1), 0, "page-crossing strcpy bytes");
            VT_EQ(dst[-1], 0x37, "page-crossing strcpy head guard");
            VT_EQ(dst[len + 1], 0x37, "page-crossing strcpy tail guard");
            memset(dst - 1, 0x37, len + 3);
            VT_EQ(memcpy_rvv(dst, src, len), dst, "page-crossing memcpy return");
            VT_EQ(memcmp(dst, src, len), 0, "page-crossing memcpy bytes");
            VT_EQ(dst[-1], 0x37, "page-crossing memcpy head guard");
            VT_EQ(dst[len], 0x37, "page-crossing memcpy tail guard");
            memset(dst - 1, 0x37, len + 3);
            VT_EQ(memset_rvv(dst, 0x1a5, len), dst, "page-crossing memset return");
            VT_EQ(memcmp(dst, src, len), 0, "page-crossing memset bytes");
            VT_EQ(dst[-1], 0x37, "page-crossing memset head guard");
            VT_EQ(dst[len], 0x37, "page-crossing memset tail guard");
            for (unsigned direction = 0; direction < 2; direction++) {
                for (unsigned j = 0; j < len + 2; j++)
                    dst[j] = (uint8_t) j;
                memcpy(ref, dst, len + 2);
                unsigned d = direction, s = 1 - direction;
                memcpy(b_, ref + s, len);
                memcpy(ref + d, b_, len);
                VT_EQ(memmove_rvv(dst + d, dst + s, len), dst + d, "page-crossing memmove return");
                VT_EQ(memcmp(dst, ref, len + 2), 0, "page-crossing memmove overlap and guards");
            }
        }
    }
    VT_EQ(vt_trap_count, 0, "no page-crossing destination traps");
}

static void test_main_dispatch_edges(void)
{
    static const unsigned lengths[] = {0,   1,   2,   3,   4,   5,   6,   7,   8,   9,   16,  17,
                                       31,  32,  33,  63,  64,  65,  71,  72,  73,  79,  80,  81,
                                       119, 120, 121, 127, 128, 129, 255, 256, 257, 258, 259, 260,
                                       261, 262, 263, 264, 265, 383, 384, 385, 511, 512, 513};
    for (unsigned li = 0; li < sizeof lengths / sizeof lengths[0]; li++) {
        unsigned n = lengths[li];
        if (!selected_length(n))
            continue;
        for (unsigned off = 0; off < 8; off++) {
            string_case(10, n, off);
            uint8_t *s = a_ + 16 + off;
            memset(s, 0x80, n);
            s[n] = 0;
            memset(b_, 0x77, sizeof b_);
            VT_EQ(strlen_rvv((char *) s), n, "strlen dispatch edge");
            VT_EQ(strlen_rvv_entry((char *) s), n, "strlen callable entry");
            VT_EQ(strchr_rvv_entry((char *) s, 0x100), s + n, "strchr callable entry");
            VT_EQ(strchr_rvv((char *) s, 0x100), s + n, "strchr converted NUL");
            VT_EQ(strchr_rvv((char *) s, -128), n ? s : 0, "strchr unsigned hit");
            VT_EQ(strchr_rvv((char *) s, 0x181), 0, "strchr unsigned miss");
            memset(b_, 0x77, sizeof b_);
            VT_EQ(strcpy_rvv((char *) b_ + 16 + off, (char *) s),
                  b_ + 16 + off,
                  "strcpy dispatch return");
            VT_EQ(memcmp(b_ + 16 + off, s, n + 1), 0, "strcpy dispatch contents");
            VT_EQ(b_[15 + off], 0x77, "strcpy dispatch leading guard");
            VT_EQ(b_[17 + off + n], 0x77, "strcpy dispatch trailing guard");
            VT_EQ(strcpy_rvv_entry((char *) b_ + 16 + off, (char *) s),
                  b_ + 16 + off,
                  "strcpy callable return");
            VT_EQ(memcmp(b_ + 16 + off, s, n + 1), 0, "strcpy callable contents");
        }
        string_case(10, n, 8);
        memset(a_, 0x80, sizeof a_);
        memcpy(b_, a_, sizeof a_);
        b_[n] = 0x7f;
        VT_EQ(memcmp_rvv(a_, b_, n), 0, "memcmp ignores bytes beyond count");
        b_[n] = 0x80;
        for (unsigned pos = 0; pos < n; pos++) {
            b_[pos] = pos & 1 ? 0 : 0xff;
            VT_EQ(memcmp_rvv(a_, b_, n),
                  (unsigned long) (long) (0x80 - b_[pos]),
                  "memcmp aligned first difference");
            b_[pos] = 0x80;
        }
    }
    if (selected_length(0)) {
        string_case(10, 0, 9);
        memset(a_, 0x80, sizeof a_);
        memcpy(b_, a_, sizeof a_);
        b_[7] = 0;
        b_[8] = 0xff;
        VT_EQ(memcmp_rvv(a_, b_, 256), 128, "memcmp first differing word");
        b_[1] = 0xff;
        VT_EQ(memcmp_rvv(a_, b_, 256), (unsigned long) -127l, "memcmp first differing byte");
        /* Zero length must not dereference either argument. */
        VT_EQ(memcmp_rvv(0, 0, 0), 0, "memcmp zero length");
        VT_EQ(memcmp_rvv_entry(0, 0, 0), 0, "memcmp callable zero length");
        b_[0] = 1;
        VT_EQ(memcmp_rvv_entry(a_, b_, 8), 127, "memcmp callable difference");
    }
}


static void test_main_page_end(void)
{
    uint8_t *end = (uint8_t *) VT_FF_END;
    for (unsigned len = 0; len <= 200; len += LSTEP) {
        if (!selected_length(len))
            continue;
        string_case(10, len, 10);
        uint8_t *s = end - (len + 1);
        make_string(s, len);
        VT_EQ(strlen_rvv((char *) s), len, "strlen at the page end");
        VT_EQ(strchr_rvv((char *) s, 0), s + len, "strchr NUL at the page end");
        memset(b_, 0x33, sizeof b_);
        char *result = strcpy_rvv((char *) b_ + 8, (char *) s);
        int mismatch = memcmp(b_ + 8, s, len + 1);
        VT_TRUE(result == (char *) b_ + 8 && mismatch == 0, "strcpy at the page end and return");
        VT_EQ(b_[8 + len + 1], 0x33, "strcpy guard at the page end");
    }
    static const unsigned counts[] = {
        0, 1, 7, 8, 9, 127, 128, 129, 255, 256, 257, 264, 384, 512, 513};
    for (unsigned i = 0; i < sizeof counts / sizeof counts[0]; i++) {
        if (!selected_length(counts[i]))
            continue;
        string_case(10, counts[i], 11);
        uint8_t *s = end - counts[i];
        VT_EQ(memcmp_rvv(s, s, counts[i]), 0, "memcmp at the page end");
    }
    VT_EQ(vt_trap_count, 0, "no trap from bounded or string reads");
}

static void test_main_directed(void)
{
    test_main_dispatch_edges();
    test_main_page_end();
}

int main(void)
{
    vt_enable_vector();
    vt_trap_install();

    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 1)
        run_section("memcpy", test_memcpy);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 2)
        run_section("aligned_copy", test_aligned_word_copies);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 3)
        run_section("memmove", test_memmove);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 4)
        run_section("memset", test_memset);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 5)
        run_section("memcmp", test_memcmp);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 6)
        run_section("strings", test_strings);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 7)
        run_section("page_end", test_page_end);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 8)
        run_section("prefix", test_prefix_boundaries);
    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 9)
        run_section("page_cross", test_page_crossing_destinations);

    if (VEC_STRING_SECTION == 0 || VEC_STRING_SECTION == 10)
        run_section("dispatch", test_main_directed);

#if defined(VT_SPIKE) && VEC_STRING_SECTION == 0
    test_buffer_mismatch();
#endif

    /* All sections are legal. Keep the count across section boundaries. */
    VT_EQ(vt_trap_count, 0, "unexpected string trap");
    return vt_finish("vec_string_sweep");
}
