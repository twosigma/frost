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

/*
 *    Copyright (c) 2026 John Goodacre.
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
 * Capability self-test (RVY purecap).
 *
 * Checks, in order: the capabilities the startup code made (a global's bounds,
 * a function pointer); deriving a narrower capability and removing a
 * permission; storing a capability to memory and loading it back with its tag,
 * in low RAM and in DDR; that overwriting one byte of a stored capability
 * clears its tag; and four deliberate faults taken through the trap handler:
 * a load one byte past the bounds, a store past the bounds, a store through a
 * capability without write permission, and a load through an untagged
 * capability. Each fault must report the expected CHERI cause and the faulting
 * address in mtval, and execution resumes after the faulting instruction.
 *
 * Prints one line per check and <<PASS>> or <<FAIL>>.
 *
 * Built with FROST_PURECAP_APP=1 it is an S-mode application for U-Boot's
 * "go": the handler is installed in stvec, the faults arrive with scause and
 * stval (forwarded by the M-mode firmware unless it delegates them), and main
 * returns the number of failed checks to U-Boot.
 */

#include "csr.h"
#include "purecap.h"
#include "trap.h"
#include "uart.h"

#include <stdint.h>

#define CAUSE_CHERI_LOAD 33UL
#define CAUSE_CHERI_STORE 34UL

void cap_test_trap_entry(void);

static volatile unsigned long trap_count;
static volatile unsigned long trap_cause;
static volatile unsigned long trap_tval;

static uint64_t slots[8] = {0x1111, 0x2222, 0x3333, 0x4444, 0x5555, 0x6666, 0x7777, 0x8888};
static void *volatile cell[2];
/* In the cached DDR region in the low-BRAM build as well. */
static void *volatile ddr_cell[2] __attribute__((section(".ddr_bss")));
static int failures;

static void check(const char *name, int ok)
{
    uart_printf("  %s: %s\n", ok ? "PASS" : "FAIL", name);
    if (!ok)
        failures++;
}

/* Called from trap_entry.S. Records the trap and returns the capability to
 * resume at: the instruction after the one that trapped. */
void *cap_test_trap(unsigned long cause, unsigned long tval, void *epc)
{
    trap_count = trap_count + 1;
    trap_cause = cause;
    trap_tval = tval;
    uint16_t insn = *(const uint16_t *) epc;
    return (char *) epc + ((insn & 3) == 3 ? 4 : 2);
}

static int __attribute__((noinline)) add_one(int x)
{
    return x + 1;
}
static int (*volatile function_pointer)(int) = add_one;

/* One access that is expected to trap. volatile keeps the access. */
static uint64_t __attribute__((noinline)) load_u64(const volatile uint64_t *p)
{
    return *p;
}
static void __attribute__((noinline)) store_u64(volatile uint64_t *p, uint64_t v)
{
    *p = v;
}

static int trapped(unsigned long count_before, unsigned long cause, unsigned long address)
{
    return trap_count == count_before + 1 && trap_cause == cause && trap_tval == address;
}

static void test_store_reload(const char *where, void *volatile *mem)
{
    uint64_t *narrow = __builtin_cheri_bounds_set(&slots[2], 2 * sizeof(uint64_t));

    uart_printf("capability store and reload, %s (0x%lx)\n",
                where,
                (unsigned long) __builtin_cheri_address_get(mem));
    mem[0] = narrow;
    mem[1] = 0;
    uint64_t *back = mem[0];
    check("reloaded capability has its tag", __builtin_cheri_tag_get(back));
    check("reloaded capability is identical", __builtin_cheri_equal_exact(back, narrow));
    check("data read through it", back[0] == 0x3333 && back[1] == 0x4444);

    /* A data store over any byte of a stored capability clears its tag. */
    ((volatile uint8_t *) mem)[3] = 0;
    back = mem[0];
    check("tag cleared by a byte store", !__builtin_cheri_tag_get(back));
    check("integer store leaves the next cell untagged", !__builtin_cheri_tag_get(mem[1]));
}

static void install_trap_handler(void)
{
#ifdef FROST_PURECAP_APP
    /* As set_trap_handler() does for mtvec: an unsealed capability. */
    void *vec = __builtin_cheri_address_set(__builtin_cheri_program_counter_get(),
                                            __builtin_cheri_address_get(cap_test_trap_entry));
    __asm__ volatile("csrw stvec, %0" : : "C"(vec) :);
#else
    set_trap_handler(cap_test_trap_entry);
#endif
}

int main(void)
{
    unsigned long n;

    uart_printf("cap_test: RVY purecap capability self-test\n");
    install_trap_handler();

    uart_printf("capabilities made at start-up\n");
    check("global is tagged", __builtin_cheri_tag_get(slots));
    check("global is bounded to its object",
          __builtin_cheri_base_get(slots) == __builtin_cheri_address_get(slots) &&
              __builtin_cheri_length_get(slots) == sizeof(slots));
    check("global is not executable",
          (__builtin_cheri_perms_get(slots) & __CHERI_CAP_PERMISSION_EXECUTE__) == 0);
    check("function pointer is a sealed entry", __builtin_cheri_sealed_get(function_pointer));
    check("call through function pointer", function_pointer(41) == 42);
    check("root is tagged and unbounded",
          __builtin_cheri_tag_get(frost_purecap_root) &&
              __builtin_cheri_base_get(frost_purecap_root) == 0);

    uart_printf("derive and bound\n");
    uint64_t *narrow = __builtin_cheri_bounds_set(&slots[2], 2 * sizeof(uint64_t));
    unsigned long narrow_base = __builtin_cheri_address_get(&slots[2]);
    check("narrowed capability is tagged", __builtin_cheri_tag_get(narrow));
    check("narrowed base and length",
          __builtin_cheri_base_get(narrow) == narrow_base &&
              __builtin_cheri_length_get(narrow) == 2 * sizeof(uint64_t));
    const uint64_t *read_only =
        __builtin_cheri_perms_and(narrow, ~(unsigned long) __CHERI_CAP_PERMISSION_WRITE__);
    check("write permission removed",
          __builtin_cheri_tag_get(read_only) &&
              (__builtin_cheri_perms_get(read_only) & __CHERI_CAP_PERMISSION_WRITE__) == 0);
    /* Bounds can only shrink: asking for more than the parent clears the tag. */
    uint64_t *wider = __builtin_cheri_bounds_set(narrow, 4 * sizeof(uint64_t));
    check("widening clears the tag", !__builtin_cheri_tag_get(wider));

    test_store_reload("low RAM", cell);
    test_store_reload("DDR", ddr_cell);

    uart_printf("deliberate capability faults\n");
    n = trap_count;
    check("in-bounds load does not trap", load_u64(&narrow[1]) == 0x4444 && trap_count == n);

    n = trap_count;
    (void) load_u64(&narrow[2]);
    check("load past the bounds: cause 33, mtval = address",
          trapped(n, CAUSE_CHERI_LOAD, narrow_base + 16));

    n = trap_count;
    store_u64(&narrow[2], 0xdead);
    check("store past the bounds: cause 34, mtval = address",
          trapped(n, CAUSE_CHERI_STORE, narrow_base + 16));
    check("the store did not happen", slots[4] == 0x5555);

    n = trap_count;
    store_u64((uint64_t *) read_only, 0xdead);
    check("store without write permission: cause 34", trapped(n, CAUSE_CHERI_STORE, narrow_base));
    check("the store did not happen", slots[2] == 0x3333);

    n = trap_count;
    (void) load_u64(__builtin_cheri_tag_clear(narrow));
    check("load through an untagged capability: cause 33",
          trapped(n, CAUSE_CHERI_LOAD, narrow_base));

    uart_printf("traps taken: %lu\n", trap_count);
    if (failures == 0) {
        uart_printf("<<PASS>>\n");
    } else {
        uart_printf("%d checks failed\n<<FAIL>>\n", failures);
    }
#ifdef FROST_PURECAP_APP
    return failures;
#else
    for (;;) {
    }
#endif
}
