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

/* Both ABIs run the same assembly with the same inputs and result checks. */
#ifdef MATRIX_LINUX
#include "pmu_linux.h"
#else
#include "pmu_baremetal.h"
#endif

static const struct test tests[] = {
#define CASE(name, tier, event, sew, m, repeat, b256, b512, d256, d512, inputs, ...)               \
    {#name, #tier, name, event, sew, m, repeat, {b256, b512}, {d256, d512}, inputs},
#include "matrix.def"
#undef CASE
};

static void poison(const struct test *t)
{
    uint64_t *out = t->event == ST ? data : result;
    unsigned stride = t->run == vsse32_s64 ? 8 : 1;
    for (unsigned j = 0; j < RESULT_REGS * register_words; ++j)
        out[j * stride] = 0xdeadbeefdeadbeefUL;
}

/* Exact encoding of the positive integral inputs and sums (1..1028). */
static uint64_t fp(unsigned width, unsigned value)
{
    unsigned frac = width == 16 ? 10 : width == 32 ? 23 : 52;
    unsigned bias = width == 16 ? 15 : width == 32 ? 127 : 1023;
    unsigned e = 31 - __builtin_clz(value);
    return ((uint64_t) (bias + e - 1) << frac) + ((uint64_t) value << (frac - e));
}

static unsigned vlmax(const struct test *t)
{
    return t->groups * register_words * 64 / t->width;
}

static uint64_t element_mask(unsigned width)
{
    return UINT64_MAX >> (64 - width);
}

static uint64_t repeat_word(unsigned width, uint64_t x)
{
    uint64_t mask = element_mask(width);
    return (x & mask) * (UINT64_MAX / mask);
}

static struct job prepare(const struct test *t)
{
    unsigned width = t->width;
    if (t->input == D)
        width = 8;
    if (t->input == WI || t->input == WF)
        width *= 2;
    if (t->input == HI)
        width /= 2;
    uint64_t elem = t->input == F || t->input == WF ? fp(width, 1) : 1;
    uint64_t x = repeat_word(width, elem);
    // Each byte contributes to the e8 sum, including the last element.
    uint64_t source = t->input == RED_E8 ? 0x0201010101010101UL : x;
    struct job job = {
        t, source, t->input == IX ? 0 : x, t->input == ALT ? 0x5555555555555555UL : UINT64_MAX};
    return job;
}

/* First 64 bits after 8, 72, 264 and 2056 instructions, checked against the
 * independent AES, SHA-2 and GHASH models in test_vector_pmu.py. */
static const uint64_t aes[] = {
    0x0a720f960a720f96, 0x521e3be7521e3be7, 0x607dd7f5607dd7f5, 0xaef403b3aef403b3};
static const uint64_t sha256[] = {
    0xafcd1ce098c68c1b, 0xccadc0eb924fdae0, 0x348fa7176535d412, 0x0afdea71956de684};
static const uint64_t sha512[] = {
    0xd6818746842dda67, 0xce9f463d7b3a5cea, 0x7ff920d3fcbc383e, 0x3fe3cb59465b827a};
static const uint64_t ghash[] = {
    0x7405063a4ee28907, 0x43b8076f3941d2d9, 0x12a9ddbfda003be7, 0x2a88160133d949f1};

static int check_result(const struct test *t, unsigned trips)
{
    unsigned n = trips * t->unroll;
    unsigned ref = trips == 1 ? 0 : trips == 9 ? 1 : trips == 33 ? 2 : 3;
    unsigned words = 0;
    uint64_t expected = 0;
    int pair = 0;
#define EXPECT(len, w, x)                                                                          \
    do {                                                                                           \
        words = (len);                                                                             \
        expected = repeat_word(w, x);                                                              \
    } while (0)
#define SPLAT(w, x) EXPECT(t->groups *register_words, w, x)
#define WIDE(w, x) EXPECT(t->groups * 2 * register_words, w, x)
#define ALL(w, x) EXPECT(RESULT_REGS *register_words, w, x)
#define FIRST(x) EXPECT(1, 64, x)
#define PAIR(x)                                                                                    \
    do {                                                                                           \
        pair = 1;                                                                                  \
        SPLAT(32, x);                                                                              \
    } while (0)
#define CASE(name, tier, event, sew, m, r, b256, b512, d256, d512, i, answer, ...)                 \
    if (t->run == name) {                                                                          \
        answer;                                                                                    \
    }
#include "matrix.def"
#undef CASE
    uint64_t *out = t->event == ST ? data : result;
    unsigned second_bank = 4 * register_words; /* v28 after v24 */
    if (t->run == aes_gcm_m4 && out[second_bank] != ghash[ref]) {
        PRINT("BAD_RESULT %s GHASH\n", t->name);
        return 0;
    }
    if (t->run == vsse32_s64 || t->run == vsuxei32) {
        // Indexed stores all target offset zero. Sparse stores preserve
        // the neighboring half of each poisoned word.
        words = t->run == vsse32_s64 ? vlmax(t) : 1;
        for (unsigned j = 0; j < words; ++j) {
            if (out[j * 8] != (0xdeadbeef00000000UL | expected)) {
                PRINT("BAD_RESULT %s element=%u\n", t->name, j);
                return 0;
            }
        }
        return 1;
    }
    for (unsigned j = 0; j < words; ++j) {
        if (out[j] != expected || (pair && out[second_bank + j] != expected)) {
            PRINT("BAD_RESULT %s word=%u got=%lx expected=%lx\n", t->name, j, out[j], expected);
            return 0;
        }
    }
    return words != 0;
}

static void select_events(unsigned *e, unsigned pass, const struct test *t)
{
    // The index is the hardware counter number. Fixed selectors are placed
    // first on Linux so flexible vector events cannot take their counters.
    static const unsigned sets[][NCOUNTERS] = {
        {0, 0, 0, ACTIVE, GRP, MUL, DOT, FP, CRYPTO, CYCLES, LD},
        {0, 0, 0, ACTIVE, FE, RAW, PORT, DESC, WAIT, CYCLES, ITER},
        {0, 0, 0, BOTH, CONFIG, 0x15, 0x14, 7, 0x10, CYCLES, INSTRET},
    };
    for (int k = 3; k <= 10; ++k)
        e[k] = sets[pass][k];
    if (pass == A && t->event == ST)
        e[6] = ST;
    if (pass == A && t->run == dot4_ld_m2)
        e[8] = BOTH;
}

// The complete simulation transcript must fit in the 16 KiB TX FIFO.
// Name each train once in its CSV row. Single-row supervisor simulations
// and full builds keep the kernel name on every auxiliary record.
#if defined(MATRIX_SIM) && !defined(MATRIX_SMODE)
#define AUX_ROW(label, fmt, ...) PRINT(#label "," fmt "\n", __VA_ARGS__)
#else
#define AUX_ROW(label, fmt, ...) PRINT("VECUTIL_" #label ",%s," fmt "\n", t->name, __VA_ARGS__)
#endif

static int run(const struct test *t)
{
    struct job job = prepare(t);
    unsigned events[NCOUNTERS];
    unsigned trips = iterations + 1;
    unsigned wide = register_words == MAX_REGISTER_WORDS;
    // Eight-lane vsmul writes through the product stream.
    unsigned event = wide && VEC_MUL_LANES == 8 && t->run == frac_e16 ? MUL : t->event;
    int gate = t->tier[0] == 'A' && t->tier[1] == '1' && (ENV[1] == '0' || ENV[1] == '2');
#ifdef MATRIX_SIM
    // At VLEN 512 the final vs8r.v stores twice as many sectors. Run the
    // short m4 product trains longer at both lane counts. Still charge
    // the full seed, result store and drain against the same A1 threshold.
    if (gate) {
        int product_m4 = t->groups == 4 && (event == MUL || event == DOT);
        trips = (wide && product_m4 ? 8 : 4) * iterations + 1;
    }
#endif
    unsigned long counts[CONFIG + 1] = {0};
    unsigned long cycles = 0, active = 0;
    unsigned blocker = 0;
    const char *reasons[] = {"issue", "dependency", "port", "descriptor", "memory", "executor"};
    if (event == LD || t->run == dot4_ld_m2) {
        unsigned words = 512;
#ifndef MATRIX_SIM
        if (t->run == vle32_m8_stream_2m) {
            words = (2U << 20) / sizeof(uint64_t);
            trips = words / (t->unroll * t->groups * register_words);
        }
#endif
        for (unsigned j = 0; j < words; ++j)
            data[j] = 0x100000001UL;
    }
#ifdef MATRIX_LINUX
    if (ENV[1] == '3') {
        poison(t);
        stress(&job);
        if (!check_result(t, 1))
            return 0;
    }
    if (ENV[1] == '4' && !passes) {
        poison(t);
        unsigned long start = ticks();
        invoke(&job, 1);
        PRINT("VECUTIL_ONESHOT,%s,%lu\n", t->name, ticks() - start);
        return check_result(t, 1);
    }
#endif
    poison(t);
    invoke(&job, 1);
    if (!check_result(t, 1))
        return 0;
    if (!passes) {
        poison(t);
        invoke(&job, trips);
        return check_result(t, trips);
    }
    for (unsigned p = A; p <= C; ++p) {
        if (!(passes & (1U << p)))
            continue;
        struct sample lo, hi;
        select_events(events, p, t);
        poison(t);
        if (!measure(events, &lo, &job, 1) || !check_result(t, 1))
            return 0;
        poison(t);
        if (!measure(events, &hi, &job, trips) || !check_result(t, trips))
            return 0;
        if (hi.value[CYCLES] <= lo.value[CYCLES] || (p != C && hi.value[3] <= lo.value[3])) {
            PRINT("BAD_WINDOW %s pass=%u\n", t->name, p);
            return 0;
        }
        for (int j = 3; j <= 10; ++j)
            counts[events[j]] = hi.value[j];
        if (p == A) {
            // Subtract the measured seed or result-store beats. Check both
            // windows against the known train length. Always charge the full
            // elapsed time, since short-run cache and branch costs can vary.
            unsigned long setup = event == GRP ? 32 : event == ST ? 2 * register_words : 0;
            unsigned long per_trip = t->unroll * t->beats[wide];
            unsigned long control = 0;
            for (int j = 3; j <= 10; ++j)
                if (events[j] == event)
                    control = lo.value[j];
            cycles = counts[CYCLES];
            active = counts[ACTIVE];
            if (control != setup + per_trip || counts[event] != setup + trips * per_trip ||
                (event == DOT && counts[MUL] != counts[DOT]) ||
                (event == MUL && counts[DOT] != 0)) {
                PRINT("BAD_EVENT %s code=%x short=%lu long=%lu expected=%lu\n",
                      t->name,
                      event,
                      control,
                      counts[event],
                      setup + trips * per_trip);
                return 0;
            }
            counts[event] -= control - per_trip;
            AUX_ROW(DELTA,
                    "%lu,%lu,%lu",
                    cycles - lo.value[CYCLES],
                    active - lo.value[3],
                    counts[event] - per_trip);
        } else if (p == B) {
            for (unsigned j = FE; j <= ITER; ++j)
                if (counts[j] > counts[blocker])
                    blocker = j;
            AUX_ROW(B,
                    "%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu",
                    counts[CYCLES],
                    counts[ACTIVE],
                    counts[FE],
                    counts[RAW],
                    counts[PORT],
                    counts[DESC],
                    counts[WAIT],
                    counts[ITER]);
        } else {
            AUX_ROW(C,
                    "%lu,%lu,%lu,%lu,%lu,%lu,%lu,%lu",
                    counts[CYCLES],
                    counts[INSTRET],
                    counts[0x10],
                    counts[0x14],
                    counts[0x15],
                    counts[7],
                    counts[BOTH],
                    counts[CONFIG]);
        }
    }
    if (!(passes & 1))
        return 1;
    unsigned long beats = counts[event];
    unsigned long capacity = cycles * t->divisor[wide];
    unsigned long bp = (10000 * beats + capacity / 2) / capacity;
    int ok = active <= cycles && beats <= active && beats <= capacity &&
             (!gate || 5 * beats >= 4 * capacity);
    PRINT("VECUTIL_CSV,%s,%s,%s,%u,%lu,%lu,%lu,%lu.%02lu,%u,%s,%s\n",
          t->name,
          t->tier,
          ENV,
          trips,
          cycles,
          active,
          beats,
          bp / 100,
          bp % 100,
          gate ? 80 : 0,
          blocker ? reasons[blocker - FE] : "none",
          !ok    ? "FAIL"
          : gate ? "PASS"
                 : "INFO");
    return ok;
}

#ifdef MATRIX_LINUX
int main(int argc, char **argv)
{
    if (!init(argc, argv))
        return 1;
#else
int main(void)
{
    if (!init()) {
        PRINT("Requires VLEN 256 or 512\n<<FAIL>>\n");
        return 1;
    }
#endif
    int ok = 1;
    unsigned done = 0;
    for (unsigned i = 0; i < sizeof tests / sizeof *tests; ++i) {
        const struct test *t = tests + i;
        if (only && strcmp(only, t->name))
            continue;
        ok &= run(t);
        ++done;
    }
#ifdef MATRIX_LINUX
    free(data);
    if (!done)
        PRINT("Unknown kernel\n");
    return !(done && ok);
#else
    VT_EQ(vt_trap_count, 0, "unexpected exception");
    VT_TRUE(done && ok, "matrix");
    return vt_finish("vec_util_matrix");
#endif
}
