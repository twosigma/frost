/*
 * Copyright (c) 2026 John Goodacre.
 *
 * Fetch-alignment probe. With fixed 8-byte sequential steps, an odd-word
 * entry used to keep odd windows, one in four straddling
 * two lines and waiting for both. With realignment at the line boundary, every
 * entry streams at the even-entry rate after its entry line and realignment.
 * Check both runs of each stream and report the second. fa_time issues fence.i
 * before each run, so the instruction cache is invalidated before measurement.
 * FETCH_ALIGN_LIMITS turns the cached-DDR comparison into a pass/fail check:
 * each entry within 1/16 + 48 cycles of the even entry.
 */
#include "uart.h"

struct result {
    unsigned long t0, t1, t2, t3, retired;
};
extern unsigned long fa_time(void (*entry)(void), struct result *result);
extern void fa_ddr_w0(void), fa_ddr_w1(void), fa_ddr_w7(void), fa_ddr_h28(void), fa_ddr_h30(void);
extern void fa_bram_w0(void), fa_bram_w1(void), fa_bram_w7(void), fa_bram_h28(void),
    fa_bram_h30(void);

static int failures;

static unsigned long run(const char *tier, const char *name, void (*entry)(void))
{
    struct result r;
    unsigned long cycles = 0;
    /* Both w7 and h28 start at offset 28. Only h28 has a leading c.nop
     * before the 2048 adds. Also count call, return and three counter reads. */
    unsigned long expected = 2048 + 5 + (entry == fa_ddr_h28 || entry == fa_bram_h28);
    for (int i = 0; i < 2; i++) {
        cycles = fa_time(entry, &r);
        if (r.t0 != 512 * 3 || r.t1 != 512 * 5 || r.t2 != 512 * 0x55 || r.t3 != 512 * 7 ||
            r.retired != expected || cycles < 2048 / 2) {
            uart_printf("FA %s %s run %d invalid: %lu %lu %lu %lu instret=%lu cycles=%lu\n",
                        tier,
                        name,
                        i + 1,
                        r.t0,
                        r.t1,
                        r.t2,
                        r.t3,
                        r.retired,
                        cycles);
            failures++;
        }
    }
    uart_printf("FA %s %s entry=%lx sum=%lu cycles=%lu\n",
                tier,
                name,
                (unsigned long) entry,
                r.t0 + r.t1 + r.t2 + r.t3,
                cycles);
    return cycles;
}

static void tier(const char *t, void (*const e[5])(void), int limits)
{
    static const char *const names[5] = {"w0", "w1", "w7", "h28", "h30"};
    unsigned long base = run(t, names[0], e[0]);
    for (int i = 1; i < 5; i++) {
        unsigned long c = run(t, names[i], e[i]);
        if (limits && c > base + base / 16 + 48) {
            uart_printf("FA %s %s %lu cycles against %lu at an even entry\n", t, names[i], c, base);
            failures++;
        }
    }
}

int main(void)
{
    static void (*const ddr[5])(void) = {fa_ddr_w0, fa_ddr_w1, fa_ddr_w7, fa_ddr_h28, fa_ddr_h30};
    static void (*const bram[5])(void) = {
        fa_bram_w0, fa_bram_w1, fa_bram_w7, fa_bram_h28, fa_bram_h30};
    int limits = 0;
#ifdef FETCH_ALIGN_LIMITS
    limits = 1;
#endif
    uart_puts("FA begin\n");
    tier("ddr", ddr, limits);
    tier("bram", bram, 0);
    if (failures) {
        uart_printf("<<FAIL>> %d fetch-alignment checks\n", failures);
        return 1;
    }
    uart_puts("FA <<PASS>>\n");
    return 0;
}
