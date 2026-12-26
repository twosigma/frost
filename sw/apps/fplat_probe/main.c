/*
 * Copyright (c) 2026 John Goodacre.
 *
 * This bare-metal floating-point latency and throughput probe prints
 * cycles per operation, in hundredths, for dependent add/subtract, multiply,
 * FMA (through the addend and through the multiplicand), divide, sign-injection,
 * and min/max chains, for a square-root/add pair, and for independent add,
 * multiply and FMA streams at both precisions. Dependent roots cover half,
 * single and double precision. FP load-to-use measures fld and
 * fmv.x.d per ring node against ld on the same ring. All rows check result bits
 * or pointers, retired instructions and minimum cycles. FPLAT_LIMITS caps the
 * dependent add, multiply, FMA, divide, and fast-pipe figures, the three
 * independent streams, and FP load-to-use.
 */
#include "uart.h"
#include <stdint.h>

struct result {
    unsigned long retired, bits[16];
};
typedef unsigned long loop(unsigned long, const void *, unsigned long, struct result *);
extern loop fadd_dep_s, fadd_dep_d, fmul_dep_s, fmul_dep_d, fmadd_acc_s, fmadd_acc_d, fmadd_mul_s,
    fmadd_mul_d, fdiv_dep_s, fdiv_dep_d, fsqrt_pair_s, fsqrt_pair_d, fadd_thr_s, fadd_thr_d,
    fmul_thr_s, fmul_thr_d, fmadd_thr_s, fmadd_thr_d, fsgnj_dep_s, fsgnj_dep_d, fmin_dep_s,
    fmin_dep_d, fld_chase, ld_chase, fsqrt_dep_h, fsqrt_dep_s, fsqrt_dep_d;

/* Doubles at 0, singles at byte 128; the slots match loops.S. */
static union {
    double d[16];
    float s[64];
} konst;

static void set_const(unsigned k, double v)
{
    konst.d[k] = v;
    konst.s[32 + k] = (float) v;
}

/* 64 ring nodes, 64 bytes apart. */
#define RING_NODES 64
static unsigned long ring[RING_NODES * 8] __attribute__((aligned(64)));

#define GROUPS 6

struct test {
    const char *name;
    loop *fn;
    unsigned per_body;
    unsigned long limit; /* hundredths of a cycle, 0 for none */
    unsigned long expected;
};

static int failures;

static void
measure(const struct test *test, const void *arg, unsigned warm_groups, unsigned long id)
{
    struct result r;
    test->fn(warm_groups, arg, 0, &r);
    unsigned long cycles = test->fn(GROUPS, arg, id, &r);
    /* Two instructions per pair (also when reporting per pair or node),
     * sixteen per stream body, two loop instructions and three counter reads. */
    unsigned results = test->per_body == 16 ? 16 : 1;
    unsigned body = GROUPS * (16 * (test->per_body == 16 ? 16 : 2) + 2);
    if (r.retired != body + 3 || cycles < body / 2) {
        uart_printf("FPLAT invalid %s cycles=%lu instret=%lu\n", test->name, cycles, r.retired);
        failures++;
        return;
    }
    for (unsigned i = 0; i < results; i++) {
        if (r.bits[i] != test->expected) {
            uart_printf("FPLAT %s result %u = %lx, expected %lx\n",
                        test->name,
                        i,
                        r.bits[i],
                        test->expected);
            failures++;
            return;
        }
    }
    unsigned long v = cycles * 100 / (GROUPS * 16ul * test->per_body);
    uart_printf("FPLAT %s cycles/op=%lu.%02lu\n", test->name, v / 100, v % 100);
#ifdef FPLAT_LIMITS
    if (test->limit && v > test->limit) {
        uart_printf("FPLAT over limit: %s above %lu.%02lu\n",
                    test->name,
                    test->limit / 100,
                    test->limit % 100);
        failures++;
    }
#endif
}

/* Limits (hundredths): target cycles (dependent add/multiply/FMA
 * 6-7 cycles, one independent operation per cycle, divide about 15 / 25,
 * fast sign and min/max about 2, and FP load-to-use on the early wakeup)
 * with a small margin. */
#ifndef LIM_DEP
#define LIM_DEP 750
#endif
#ifndef LIM_THR
#define LIM_THR 150
#endif
#ifndef LIM_FDIV_S
#define LIM_FDIV_S 1600
#endif
#ifndef LIM_FDIV_D
#define LIM_FDIV_D 2600
#endif
#ifndef LIM_FAST_DEP
#define LIM_FAST_DEP 250
#endif
#ifndef LIM_FLD_NODE
#define LIM_FLD_NODE 950
#endif

int main(void)
{
    set_const(0, 1.0);
    set_const(1, 1.1);
    set_const(2, 1.0 / 1.1);
    set_const(3, 0.7);
    set_const(4, -0.7);
    set_const(5, 0.5);
    set_const(6, -0.5 / 1.1);
    set_const(7, 0.25);
    set_const(8, 1.5);
    for (unsigned i = 0; i < RING_NODES; i++)
        ring[i * 8] = (unsigned long) &ring[((i * 37 + 11) % RING_NODES) * 8];

    /* IEEE round-to-nearest-even results after 96 bodies, with fused FMAs
     * and NaN-boxed singles. The inverse pairs return to 1 except fdiv.s. */
#define ONE_S 0xffffffff3f800000ul
#define ONE_D 0x3ff0000000000000ul
    static const struct test tests[] = {
        {"fadd_dep_s", fadd_dep_s, 2, LIM_DEP, ONE_S},
        {"fadd_dep_d", fadd_dep_d, 2, LIM_DEP, ONE_D},
        {"fmul_dep_s", fmul_dep_s, 2, LIM_DEP, ONE_S},
        {"fmul_dep_d", fmul_dep_d, 2, LIM_DEP, ONE_D},
        {"fmadd_acc_s", fmadd_acc_s, 2, LIM_DEP, ONE_S},
        {"fmadd_acc_d", fmadd_acc_d, 2, LIM_DEP, ONE_D},
        {"fmadd_mul_s", fmadd_mul_s, 2, LIM_DEP, ONE_S},
        {"fmadd_mul_d", fmadd_mul_d, 2, LIM_DEP, ONE_D},
        {"fdiv_dep_s", fdiv_dep_s, 2, LIM_FDIV_S, 0xffffffff3f7ffffcul},
        {"fdiv_dep_d", fdiv_dep_d, 2, LIM_FDIV_D, ONE_D},
        {"fsqrt_pair_s", fsqrt_pair_s, 1, 0, 0xffffffff3fba827aul},
        {"fsqrt_pair_d", fsqrt_pair_d, 1, 0, 0x3ff7504f333f9de7ul},
        {"fadd_thr_s", fadd_thr_s, 16, LIM_THR, 0xffffffff3fe66666ul},
        {"fadd_thr_d", fadd_thr_d, 16, LIM_THR, 0x3ffccccccccccccdul},
        {"fmul_thr_s", fmul_thr_s, 16, LIM_THR, 0xffffffff3f451eb8ul},
        {"fmul_thr_d", fmul_thr_d, 16, LIM_THR, 0x3fe8a3d70a3d70a4ul},
        {"fmadd_thr_s", fmadd_thr_s, 16, LIM_THR, 0xffffffff3fa28f5cul},
        {"fmadd_thr_d", fmadd_thr_d, 16, LIM_THR, 0x3ff451eb851eb852ul},
        {"fsgnj_dep_s", fsgnj_dep_s, 2, LIM_FAST_DEP, ONE_S},
        {"fsgnj_dep_d", fsgnj_dep_d, 2, LIM_FAST_DEP, ONE_D},
        {"fmin_dep_s", fmin_dep_s, 2, LIM_FAST_DEP, ONE_S},
        {"fmin_dep_d", fmin_dep_d, 2, LIM_FAST_DEP, ONE_D},
    };
    uart_puts("FPLAT begin\n");
    for (unsigned i = 0; i < sizeof tests / sizeof tests[0]; i++)
        measure(&tests[i], &konst, 1, 0x7800 + i);
    /* At 96 and 192 hops the 64-node permutation reaches nodes 32 and 0. */
    const struct test fld = {
        "fld_fmv_node", fld_chase, 1, LIM_FLD_NODE, (unsigned long) &ring[32 * 8]};
    const struct test ld = {"ld_node", ld_chase, 2, 0, (unsigned long) &ring[0]};
    measure(&fld, ring, RING_NODES / 16, 0x7880);
    measure(&ld, ring, RING_NODES / 32, 0x7881);
    /* sqrt(1 - u) rounds back to 1 - u under RNE, where u is the spacing
     * immediately below 1. Each iteration needs the full root precision. */
    static const struct test roots[] = {
        {"fsqrt_dep_h", fsqrt_dep_h, 2, 0, 0xffffffffffff3bfful},
        {"fsqrt_dep_s", fsqrt_dep_s, 2, 0, 0xffffffff3f7ffffful},
        {"fsqrt_dep_d", fsqrt_dep_d, 2, 0, 0x3feffffffffffffful},
    };
    for (unsigned i = 0; i < sizeof roots / sizeof roots[0]; i++)
        measure(&roots[i], &roots[i].expected, 1, 0x7890 + i);
    if (failures) {
        uart_printf("<<FAIL>> %d failed FP probe checks\n", failures);
        return 1;
    }
    uart_puts("<<PASS>>\n");
    return 0;
}
