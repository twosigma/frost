//    Copyright (c) 2026 John Goodacre.
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

// Random capability and integer accesses against an integer-only model.
//
// soak runs SOAK_BATCHES batches. A batch is run twice from one state of a
// xorshift64 sequence: first on the window, at full speed, with the result of
// every load and atomic logged; then on the model, which keeps each granule as
// 16 bytes and a tag and is reached by byte and doubleword accesses only.
// Every logged result must be the model's. A batch is 1 to 16 stores and
// atomics, then 4 loads, so the loads meet the stores still on their way.
//
// The DDR window is 128 granules: 16 in each of 8 blocks 64 KiB apart, which
// share a few cache sets, so every batch evicts lines. Its accesses are SY;
// SD, SW, SH and SB, one in four of them anywhere in the granule; AMOSWAP.Y;
// LR.Y with SC.Y; AMOADD.D and AMOSWAP.W; LY, and integer loads.
//
// Low RAM is not covered. A load from it may skip the store queue when no
// store there overlaps it, and random accesses to a low-RAM window did not
// find a fault in that overlap check; the tomasulo_wrapper and load_queue
// benches test it.
//
// There is no global data: purecap code reaches it through a table of
// capabilities, and no start-up code fills one here.
typedef unsigned char u8;
typedef unsigned int u32;
typedef unsigned long u64;

#ifndef SOAK_SEED
#define SOAK_SEED 0x243f6a8885a308d3UL
#endif
#ifndef SOAK_BATCHES
#define SOAK_BATCHES 96
#endif

#define DDR_GRANULES 128
#define BLOCK_STRIDE 0x10000UL
#define MODEL 0x80208000UL
#define TAGS 0x80209000UL
#define LOG 0x8020a000UL

struct result {
    u64 lo, hi, tag;
};
enum kind { STORE_CAP, STORE, SWAP_CAP, PAIR_CAP, ADD_D, SWAP_W, LOAD_CAP, LOAD };
struct step {
    enum kind kind;
    unsigned granule;
    unsigned offset, bytes; // integer accesses
    u64 value;              // the integer data, or the capability's address
    unsigned shape;         // which capability
};

static inline char *at(char *root, u64 address)
{
    return __builtin_cheri_address_set(root, address);
}
static inline u64 high(const void *c)
{
    u64 v;
    __asm__("yhir %0, %1" : "=r"(v) : "C"(c));
    return v;
}

static inline u64 next(u64 *s)
{
    *s ^= *s << 13;
    *s ^= *s >> 7;
    *s ^= *s << 17;
    return *s >> 11;
}

static inline __attribute__((always_inline)) struct step choose(u64 *s, int load)
{
    u64 r = next(s);
    struct step t;
    unsigned k = r >> 9 & 15;

    t.granule = r & (DDR_GRANULES - 1);
    t.shape = r >> 7 & 3;
    t.value = next(s);
    t.bytes = 1U << (r >> 13 & 3);
    if (load)
        t.kind = k < 9 ? LOAD_CAP : LOAD;
    else
        t.kind = k < 5    ? STORE_CAP
                 : k < 10 ? STORE
                 : k < 12 ? SWAP_CAP
                 : k < 14 ? PAIR_CAP
                 : k < 15 ? ADD_D
                          : SWAP_W;
    if (t.kind == ADD_D)
        t.bytes = 8;
    if (t.kind == SWAP_W)
        t.bytes = 4;
    t.offset = r >> 17 & 15;
    if ((r >> 21 & 3) || t.kind == ADD_D || t.kind == SWAP_W)
        t.offset &= ~(t.bytes - 1);
    else if (t.offset > 16 - t.bytes)
        t.offset = 16 - t.bytes;
    return t;
}

// The root; a bounded capability; one with fewer permissions; an untagged one.
static inline __attribute__((always_inline)) void *capability(char *root, const struct step *t)
{
    if (t->shape == 1)
        return __builtin_cheri_bounds_set(at(root, t->value & 0x7ffffff0),
                                          0x100 | (t->value >> 40 & 0xf0));
    if (t->shape == 2)
        return __builtin_cheri_perms_and(at(root, t->value), ~0x20000UL);
    if (t->shape == 3)
        return __builtin_cheri_tag_clear(at(root, t->value));
    return at(root, t->value);
}

// The access itself, on the window.
static inline __attribute__((always_inline)) struct result
access(char *root, char *granule, const struct step *t)
{
    struct result out = {0, 0, 0};
    char *p = granule + t->offset;
    void *c = capability(root, t), *old = 0;
    u64 failed;

    switch (t->kind) {
        case STORE_CAP:
            __asm__ volatile("sy %1, 0(%0)" ::"C"(granule), "C"(c) : "memory");
            return out;
        case STORE:
            if (t->bytes == 8)
                __asm__ volatile("sd %1, 0(%0)" ::"C"(p), "r"(t->value) : "memory");
            else if (t->bytes == 4)
                __asm__ volatile("sw %1, 0(%0)" ::"C"(p), "r"(t->value) : "memory");
            else if (t->bytes == 2)
                __asm__ volatile("sh %1, 0(%0)" ::"C"(p), "r"(t->value) : "memory");
            else
                __asm__ volatile("sb %1, 0(%0)" ::"C"(p), "r"(t->value) : "memory");
            return out;
        case SWAP_CAP:
            __asm__ volatile("amoswap.y %0, %2, (%1)"
                             : "=&C"(old)
                             : "C"(granule), "C"(c)
                             : "memory");
            break;
        case PAIR_CAP:
            __asm__ volatile("1: lr.y %0, (%2)\n sc.y %1, %3, (%2)\n bnez %1, 1b"
                             : "=&C"(old), "=&r"(failed)
                             : "C"(granule), "C"(c)
                             : "memory");
            break;
        case ADD_D:
            __asm__ volatile("amoadd.d %0, %2, (%1)"
                             : "=&r"(out.lo)
                             : "C"(p), "r"(t->value)
                             : "memory");
            return out;
        case SWAP_W:
            __asm__ volatile("amoswap.w %0, %2, (%1)"
                             : "=&r"(out.lo)
                             : "C"(p), "r"(t->value)
                             : "memory");
            out.lo = (u32) out.lo;
            return out;
        case LOAD_CAP:
            __asm__ volatile("ly %0, 0(%1)" : "=C"(old) : "C"(granule) : "memory");
            break;
        case LOAD:
            if (t->bytes == 8)
                __asm__ volatile("ld %0, 0(%1)" : "=r"(out.lo) : "C"(p) : "memory");
            else if (t->bytes == 4)
                __asm__ volatile("lwu %0, 0(%1)" : "=r"(out.lo) : "C"(p) : "memory");
            else if (t->bytes == 2)
                __asm__ volatile("lhu %0, 0(%1)" : "=r"(out.lo) : "C"(p) : "memory");
            else
                __asm__ volatile("lbu %0, 0(%1)" : "=r"(out.lo) : "C"(p) : "memory");
            return out;
    }
    out.lo = (u64) __builtin_cheri_address_get(old);
    out.hi = high(old);
    out.tag = __builtin_cheri_tag_get(old);
    return out;
}

// The same access on the model.
static __attribute__((noinline)) struct result model(char *root, const struct step *t)
{
    volatile u64 *g = (volatile u64 *) at(root, MODEL + 16 * t->granule);
    volatile u8 *b = (volatile u8 *) g + t->offset;
    volatile u8 *tagged = (volatile u8 *) at(root, TAGS + t->granule);
    int whole = t->kind == STORE_CAP || t->kind == SWAP_CAP || t->kind == PAIR_CAP;
    struct result out = {0, 0, 0};

    if (t->kind == LOAD || t->kind == ADD_D || t->kind == SWAP_W) {
        for (unsigned n = t->bytes; n--;)
            out.lo = out.lo << 8 | b[n];
    } else if (t->kind != STORE && t->kind != STORE_CAP) {
        out.lo = g[0];
        out.hi = g[1];
        out.tag = *tagged;
    }
    if (whole) {
        void *c = capability(root, t);
        g[0] = (u64) __builtin_cheri_address_get(c);
        g[1] = high(c);
        *tagged = (u8) __builtin_cheri_tag_get(c);
    } else if (t->kind != LOAD && t->kind != LOAD_CAP) {
        u64 v = t->kind == ADD_D ? out.lo + t->value : t->value;
        for (unsigned n = 0; n < t->bytes; n++, v >>= 8)
            b[n] = (u8) v;
        *tagged = 0;
    }
    return out;
}

// Return 0, or for the first wrong result 1 in bit 32, the batch in bits 31
// to 16, the step in 15 to 8 and the access's kind in 7 to 0.
u64 soak(char *root, u64 base)
{
    char *window = at(root, base);
    volatile struct result *log = (volatile struct result *) at(root, LOG);
    u64 state = SOAK_SEED;

    for (unsigned g = 0; g < DDR_GRANULES; g++) {
        *(void *volatile *) (window + (g >> 4) * BLOCK_STRIDE + 16 * (g & 15)) = 0;
        ((volatile u64 *) at(root, MODEL))[2 * g] = 0;
        ((volatile u64 *) at(root, MODEL))[2 * g + 1] = 0;
        ((volatile u8 *) at(root, TAGS))[g] = 0;
    }
    for (unsigned batch = 0; batch < SOAK_BATCHES; batch++) {
        u64 start = state;
        unsigned stores = (unsigned) (next(&state) & 15) + 1;

        for (unsigned i = 0; i < stores + 4; i++) {
            struct step t = choose(&state, i >= stores);
            log[i] =
                access(root, window + (t.granule >> 4) * BLOCK_STRIDE + 16 * (t.granule & 15), &t);
        }
        state = start;
        next(&state);
        for (unsigned i = 0; i < stores + 4; i++) {
            struct step t = choose(&state, i >= stores);
            struct result want = model(root, &t);

            if (log[i].lo != want.lo || log[i].hi != want.hi || log[i].tag != want.tag)
                return 1UL << 32 | (u64) batch << 16 | i << 8 | t.kind;
        }
    }
    return 0;
}

#define SETS 2
#define REREAD_ROUNDS 24

// The capability that round r stores in block k of set s: a new address and
// the other tag each time.
static inline void *written(char *root, unsigned r, unsigned k, unsigned s)
{
    void *c = at(root, 0x1000 + 256 * r + 16 * k + s);
    return (r + k) & 1 ? c : __builtin_cheri_tag_clear(c);
}

static inline int same(const void *c, const void *want)
{
    return (u64) __builtin_cheri_address_get(c) == (u64) __builtin_cheri_address_get(want) &&
           high(c) == high(want) && __builtin_cheri_tag_get(c) == __builtin_cheri_tag_get(want);
}

// Read lines back at once after they leave the caches dirty, two sets at a
// time so that both of the home's write-back slots are in use. Each step
// writes one block of each set, which evicts another, and then reads the
// three likely victims. Such a read comes while the victim's write-back may
// still be on its way to memory, and must return the new capability: the old
// one, or a mixture of the two, differs from it. The rounds take turns to
// read when the new lines have arrived, after a division, and at once; and
// to read one set or the other first. Return the number of wrong results.
u64 reread(char *root, u64 base)
{
    char *window = at(root, base);
    u64 wrong = 0;

    for (unsigned r = 0; r < REREAD_ROUNDS; r++)
        for (unsigned k = 0; k < 8; k++) {
            char *p = window + k * BLOCK_STRIDE;
            void *x = written(root, r, k, 0), *y = written(root, r, k, 1);
            unsigned first = r & 1 ? 64 : 0, second = 64 - first;
            u64 wait, other;

            // The upper half of each line comes from memory, not from the
            // store, so wait is zero but known only when both have arrived.
            __asm__ volatile("sy %3, 0(%2)\n sy %4, 64(%2)\n ld %0, 32(%2)\n ld %1, 96(%2)\n"
                             "xor %0, %0, %0\n xor %1, %1, %1\n or %0, %0, %1"
                             : "=&r"(wait), "=&r"(other)
                             : "C"(p), "C"(x), "C"(y)
                             : "memory");
            if (r % 3 == 1)
                __asm__ volatile("li %0, -1\n divu %0, %0, %1\n xor %0, %0, %0"
                                 : "=&r"(wait)
                                 : "r"(k + 1UL));
            else if (r % 3 == 2)
                wait = 0;
            for (unsigned back = 3; back < 6; back++) {
                unsigned j = (k + 8 - back) & 7, q = j < k ? r : r - 1;
                char *v = window + j * BLOCK_STRIDE + wait;
                void *a, *b;

                if (!r && j >= k)
                    continue;
                __asm__ volatile("ly %0, 0(%2)\n ly %1, 0(%3)"
                                 : "=&C"(a), "=&C"(b)
                                 : "C"(v + first), "C"(v + second)
                                 : "memory");
                wrong += !same(a, written(root, q, j, first / 64)) +
                         !same(b, written(root, q, j, second / 64));
            }
        }
    return wrong;
}
