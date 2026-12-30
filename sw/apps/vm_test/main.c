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
 * Sv39 data-translation tests. M-mode sets MPP=S or U and MPRV=1 for each
 * translated access; fetch and checks stay physical. With medeleg=0, the
 * handler records the first fault and returns to an mscratch continuation.
 * A no-fault case reaches the trailing ecall (cause 11).
 *
 * Trap entry sets MPP=M, so handler data accesses stay physical despite
 * MPRV. MRET back to M leaves MPRV set and resets MPP to U: the continuation
 * must clear MPRV before any data access.
 *
 * Page tables live in cached DDR and are published with sfence.vma. Case K
 * rewrites a PTE and fences again. Data seeds need no writeback because
 * physical and translated accesses use the same PA-indexed L1D.
 */

#include <stdint.h>

#include "trap.h"

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#define FROST_DDR_CAPACITY_LOG2_BYTES 30
#endif
#include "../../common/ddr_layout.h"

#define DDR_LAST_WORD (FROST_DDR_DATA_END - 8ul)

static void uart_putc(char c)
{
    UART_TX = (uint8_t) c;
}

static void uart_puts(const char *s)
{
    while (*s)
        uart_putc(*s++);
}

static void uart_hex(unsigned long v)
{
    static const char hex[] = "0123456789ABCDEF";
    uart_puts("0x");
    for (int i = (int) (sizeof(unsigned long) * 8) - 4; i >= 0; i -= 4)
        uart_putc(hex[(v >> i) & 0xF]);
}

static volatile unsigned long g_cause;
static volatile unsigned long g_epc;
static volatile unsigned long g_tval;
static volatile unsigned long g_val;

#define LREG "ld"
#define SREG "sd"

/* M-mode bounce handler (pma_fault_test shape): record mcause/mepc/mtval
 * once per case, force MPP=M, return to the mscratch continuation. */
__attribute__((naked, aligned(4))) static void vm_trap_handler(void)
{
    __asm__ volatile("csrr t0, mcause\n"
                     "la   t1, g_cause\n" LREG " t2, 0(t1)\n"
                     "li   t3, -1\n"
                     "bne  t2, t3, 2f\n" SREG " t0, 0(t1)\n"
                     "csrr t0, mepc\n"
                     "la   t1, g_epc\n" SREG " t0, 0(t1)\n"
                     "csrr t0, mtval\n"
                     "la   t1, g_tval\n" SREG " t0, 0(t1)\n"
                     "2:\n"
                     "csrr t0, mscratch\n"
                     "csrw mepc, t0\n"
                     "li   t0, 0x1800\n"
                     "csrs mstatus, t0\n"
                     "mret\n");
}

/* Run one trigger body; a fault mid-body skips the rest of the body (the
 * continuation is past the trailing ecall). MPRV is force-cleared after
 * every case, faulting or not. */
#define RUN_CASE(body_asm, ...)                                                                    \
    do {                                                                                           \
        g_cause = ~0ul;                                                                            \
        g_epc = ~0ul;                                                                              \
        g_tval = ~0ul;                                                                             \
        __asm__ volatile("la   t0, 1f\n"                                                           \
                         "csrw mscratch, t0\n" body_asm "\n"                                       \
                         "ecall\n"                                                                 \
                         "1:\n"                                                                    \
                         :                                                                         \
                         : __VA_ARGS__                                                             \
                         : "t0", "t1", "t2", "t3", "t4", "memory");                                \
        __asm__ volatile("li t0, 0x20000\n csrc mstatus, t0" ::: "t0");                            \
    } while (0)

/* Set MPP (S=01, U=00) before MPRV. WIN_END clears MPRV on success;
 * RUN_CASE clears it after a fault. M-mode ecall and trap entry stay physical. */
#define WIN_S                                                                                      \
    "li   t4, 0x1800\n"                                                                            \
    "csrc mstatus, t4\n"                                                                           \
    "li   t4, 0x0800\n"                                                                            \
    "csrs mstatus, t4\n"                                                                           \
    "li   t4, 0x20000\n"                                                                           \
    "csrs mstatus, t4\n"
#define WIN_U                                                                                      \
    "li   t4, 0x1800\n"                                                                            \
    "csrc mstatus, t4\n"                                                                           \
    "li   t4, 0x20000\n"                                                                           \
    "csrs mstatus, t4\n"
#define WIN_END                                                                                    \
    "li   t4, 0x20000\n"                                                                           \
    "csrc mstatus, t4\n"

#define MSTATUS_SUM (1ul << 18)
#define MSTATUS_MXR (1ul << 19)

static inline void mstatus_set(unsigned long bits)
{
    __asm__ volatile("csrs mstatus, %0" : : "r"(bits));
}

static inline void mstatus_clear(unsigned long bits)
{
    __asm__ volatile("csrc mstatus, %0" : : "r"(bits));
}

static int report3(const char *name,
                   unsigned long want_cause,
                   unsigned long want_tval,
                   unsigned long want_epc,
                   int check_epc)
{
    int ok = (g_cause == want_cause) && (g_tval == want_tval) && (!check_epc || g_epc == want_epc);
    uart_puts(ok ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    uart_puts(" cause=");
    uart_hex(g_cause);
    uart_puts(" epc=");
    uart_hex(g_epc);
    uart_puts(" tval=");
    uart_hex(g_tval);
    uart_puts("\r\n");
    return ok;
}

static int report_val(const char *name, unsigned long got, unsigned long want)
{
    int ok = (got == want) && (g_cause == 11ul);
    uart_puts(ok ? "[PASS] " : "[FAIL] ");
    uart_puts(name);
    uart_puts(" val=");
    uart_hex(got);
    uart_puts(" cause=");
    uart_hex(g_cause);
    uart_puts("\r\n");
    return ok;
}

/* --------------------------------------------------------------------------
 * Physical layout (cached DDR, 64 MiB model, clear of any program image):
 *   root A   0x8100_0000   root B  0x8100_1000
 *   L1 A     0x8100_2000   L0 A    0x8100_3000
 *   L1 B     0x8100_4000   L0 B    0x8100_5000
 *   4K frames 0x8110_0000 + n*4K   2M frame 0x8120_0000
 *   1G-case touch offset 0x8300_0000 (inside the identity leaf)
 * Virtual layout: 4 KiB pages at 0x0040_0000 + n*4K (vpn2=0, vpn1=2,
 * vpn0=n); 2 MiB leaves at vpn1=16/17 (VA 0x0200_0000 / 0x0220_0000) and
 * vpn1=18 (VA 0x0240_0000, onto PA 0x4000_0000); L0 A again through flagged
 * pointers at vpn1=19..22 (VA 0x0260_0000-0x02C0_0000); the 1 GiB identity leaf at
 * vpn2=2 (VA 0x8000_0000); the bad-pointer subtree at vpn2=1 (VA
 * 0x4000_0000); a 1 GiB leaf over the device quadrant at vpn2=3 (VA
 * 0xC000_0000).
 * -------------------------------------------------------------------------- */
#define PT_ROOT_A 0x81000000ul
#define PT_ROOT_B 0x81001000ul
#define PT_L1_A 0x81002000ul
#define PT_L0_A 0x81003000ul
#define PT_L1_B 0x81004000ul
#define PT_L0_B 0x81005000ul
#define FRAME(n) (0x81100000ul + ((unsigned long) (n) << 12))
#define FRAME_2M 0x81200000ul

#define VA_4K(n) (0x00400000ul + ((unsigned long) (n) << 12))
#define VA_2M 0x02000000ul
#define VA_2M_MISALIGNED 0x02200000ul
#define VA_1G_TOUCH 0x83000000ul
#define VA_BADPTR 0x40000000ul
#define VA_BAD_DDR_PTR 0x100000000ul
#define VA_2M_DEVICE 0x02400000ul
#define VA_1G_DEVICE 0xC0000000ul

#define PTE_V (1ul << 0)
#define PTE_R (1ul << 1)
#define PTE_W (1ul << 2)
#define PTE_X (1ul << 3)
#define PTE_U (1ul << 4)
#define PTE_G (1ul << 5)
#define PTE_A (1ul << 6)
#define PTE_D (1ul << 7)
#define PTE_PPN(pa) ((((unsigned long) (pa)) >> 12) << 10)

#define SATP_SV39 (8ul << 60)

static inline void write_satp(unsigned long v)
{
    __asm__ volatile("csrw satp, %0" : : "r"(v));
}

static inline void sfence_vma(void)
{
    __asm__ volatile("sfence.vma");
}

static void build_tables(void)
{
    volatile unsigned long *root_a = (volatile unsigned long *) PT_ROOT_A;
    volatile unsigned long *root_b = (volatile unsigned long *) PT_ROOT_B;
    volatile unsigned long *l1_a = (volatile unsigned long *) PT_L1_A;
    volatile unsigned long *l0_a = (volatile unsigned long *) PT_L0_A;
    volatile unsigned long *l1_b = (volatile unsigned long *) PT_L1_B;
    volatile unsigned long *l0_b = (volatile unsigned long *) PT_L0_B;

    for (int i = 0; i < 512; i++) {
        root_a[i] = 0;
        root_b[i] = 0;
        l1_a[i] = 0;
        l0_a[i] = 0;
        l1_b[i] = 0;
        l0_b[i] = 0;
    }

    /* Root A: [0] -> L1 A; [1] -> pointer aimed at BRAM (walker PMA
     * refusal: page tables must live in cached DDR); [2] -> 1 GiB DDR
     * identity leaf; [3] -> 1 GiB leaf over the device quadrant;
     * [4] -> first page outside configured DDR (must not wrap/alias). */
    root_a[0] = PTE_PPN(PT_L1_A) | PTE_V;
    root_a[1] = PTE_PPN(0x0ul) | PTE_V;
    root_a[2] = PTE_PPN(0x80000000ul) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    root_a[3] = PTE_PPN(0x40000000ul) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    root_a[4] = PTE_PPN(FROST_DDR_RAW_END) | PTE_V;

    /* L1 A: [2] -> L0 A (the VA_4K window); [16] -> 2 MiB leaf; [17] ->
     * misaligned 2 MiB leaf (its PPN low bits are nonzero); [18] -> 2 MiB
     * leaf over the start of the device quadrant; [19..21] -> L0 A through a
     * pointer with A, D, or U set, which are reserved in a non-leaf PTE;
     * [22] -> L0 A through a pointer with G set, which a non-leaf may carry. */
    l1_a[2] = PTE_PPN(PT_L0_A) | PTE_V;
    l1_a[16] = PTE_PPN(FRAME_2M) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    l1_a[17] = PTE_PPN(FRAME(0)) | PTE_V | PTE_R | PTE_A;
    l1_a[18] = PTE_PPN(0x40000000ul) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    l1_a[19] = PTE_PPN(PT_L0_A) | PTE_V | PTE_A;
    l1_a[20] = PTE_PPN(PT_L0_A) | PTE_V | PTE_D;
    l1_a[21] = PTE_PPN(PT_L0_A) | PTE_V | PTE_U;
    l1_a[22] = PTE_PPN(PT_L0_A) | PTE_V | PTE_G;

    /* L0 A permission flavors: VA_4K(n) -> FRAME(n). */
    l0_a[0] = PTE_PPN(FRAME(0)) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    l0_a[1] = PTE_PPN(FRAME(1)) | PTE_V | PTE_R | PTE_A;                          /* R-only */
    l0_a[2] = PTE_PPN(FRAME(2)) | PTE_V | PTE_R | PTE_W | PTE_A;                  /* D=0 */
    l0_a[3] = PTE_PPN(FRAME(3)) | PTE_V | PTE_R | PTE_W | PTE_U | PTE_A | PTE_D;  /* U */
    l0_a[4] = PTE_PPN(FRAME(4)) | PTE_V | PTE_X | PTE_A;                          /* X-only */
    l0_a[5] = PTE_PPN(FRAME(5)) | PTE_V | PTE_R | PTE_W | PTE_D;                  /* A=0 */
    l0_a[6] = 0;                                                                  /* V=0 */
    l0_a[7] = PTE_PPN(FRAME(7)) | PTE_V | PTE_W | PTE_A | PTE_D;                  /* W&!R */
    l0_a[8] = PTE_PPN(FRAME(8)) | (1ul << 60) | PTE_V | PTE_R | PTE_A;            /* rsvd */
    l0_a[9] = PTE_PPN(FROST_DDR_RAW_END) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D; /* beyond DDR */
    l0_a[10] = PTE_PPN(PT_L0_A) | PTE_V;                                          /* nonleaf */
    l0_a[11] = PTE_PPN(0x40000000ul) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;     /* device */
    l0_a[12] = PTE_PPN(FRAME(12)) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;        /* K rewrite */
    l0_a[13] = PTE_PPN(FRAME(13)) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;        /* LR/SC ok */
    l0_a[14] = PTE_PPN(0x40100000ul) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;     /* unserved */
    l0_a[16] = PTE_PPN(0x40101000ul) | PTE_V | PTE_R | PTE_A;                     /* R-only hole */
#if FROST_DDR_CAPACITY_LOG2_BYTES >= 32
    l0_a[15] = PTE_PPN(FROST_DDR_DATA_END - 4096ul) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
#endif

    /* Root B: same VA_4K(0) window backed by FRAME(14) (satp-switch). */
    root_b[0] = PTE_PPN(PT_L1_B) | PTE_V;
    l1_b[2] = PTE_PPN(PT_L0_B) | PTE_V;
    l0_b[0] = PTE_PPN(FRAME(14)) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
}

/* The UART scratch register and the hole have the same low address bits.
 * The older scratch write must complete and the younger one must be flushed. */
static int check_device_store(int translated)
{
    const unsigned long base = translated ? VA_1G_DEVICE : 0x40000000ul;
    const unsigned long scratch = base + 0x101c;
    const unsigned long hole = base + 0x10101c;
    volatile uint32_t *physical_scratch = (volatile uint32_t *) 0x4000101cul;
    *physical_scratch = 0;
    mstatus_clear(0x1800ul);
    mstatus_set(0x0800ul); /* MPP=S for the MPRV access. */
    RUN_CASE("la   t0, 2f\n"
             "la   t1, g_val\n"
             "sd   t0, 0(t1)\n"
             "csrs mstatus, %2\n"
             "li   t2, 0x5a\n"
             "sw   t2, 0(%0)\n"
             "li   t2, 0xa5\n"
             "2: sw t2, 0(%1)\n"
             "sw   t2, 0(%0)\n" WIN_END,
             "r"(scratch),
             "r"(hole),
             "r"(translated ? 1ul << 17 : 0));
    int ok = report3(
        translated ? "X9 Sv39 device-hole store" : "X8 bare device-hole store", 7, hole, g_val, 1);
    if (*physical_scratch != 0x5a) {
        uart_puts("[FAIL] UART scratch after device-hole store\r\n");
        ok = 0;
    }
    return ok;
}

int main(void)
{
    int all_ok = 1;

    uart_puts("VM test (Sv39 data side, MPRV windows)\r\n");

    set_trap_handler(&vm_trap_handler);

    build_tables();

    /* Seed frames physically. */
    *(volatile unsigned long *) FRAME(0) = 0;
    *(volatile unsigned long *) FRAME(1) = 0x1111111111111111ul;
    *(volatile unsigned long *) FRAME(2) = 0x2222222222222222ul;
    *(volatile unsigned long *) FRAME(3) = 0x3333333333333333ul;
    *(volatile unsigned long *) FRAME(4) = 0x4444444444444444ul;
    *(volatile unsigned long *) FRAME(12) = 0xAAAAAAAAAAAAAAAAul;
    *(volatile unsigned long *) FRAME(13) = 0x5150515051505150ul;
    *(volatile unsigned long *) FRAME(14) = 0xBBBBBBBBBBBBBBBBul;
    *(volatile unsigned long *) (FRAME_2M + 0x12340ul) = 0;
    *(volatile unsigned long *) VA_1G_TOUCH = 0x1919191919191919ul;
#if FROST_DDR_CAPACITY_LOG2_BYTES >= 32
    *(volatile unsigned long *) DDR_LAST_WORD = 0xA1A2A3A4A5A6A7A8ul;
#endif
    /* W: a zone object at VA_4K(0)+0x800 (fields at the kernel's offsets)
     * and a NULL-terminated zoneref list at VA_4K(0)+0x100, both RW/S. */
    for (int i = 0; i < 0x90 / 8; i++)
        ((volatile unsigned long *) (FRAME(0) + 0x800))[i] =
            0x2000000000000000ul + (unsigned long) i;

    /* Publish the tables with an sfence, then enable Sv39. */
    sfence_vma();
    write_satp(SATP_SV39 | (PT_ROOT_A >> 12));

    /* Q: M-mode (MPRV=0) stays untranslated with satp live. The address is a
     * literal in the asm text because an "i" operand sign-extends 0x81100000
     * to a wild 64-bit address. */
    RUN_CASE("li  t1, 0x81100000\n" LREG " t2, 0(t1)\n"
             "la  t1, g_val\n" SREG " t2, 0(t1)");
    all_ok &= report_val("Q m-mode-untranslated", g_val, 0);

    /* A: 4K non-identity R/W round-trip through a VA in the hole. */
    RUN_CASE(WIN_S "li  t1, 0x00400000\n"
                   "li  t2, 0xD0D0D0D0D0D0D0D\n" SREG " t2, 0(t1)\n"
                   "mv  t2, zero\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("A 4k-rw-roundtrip", g_val, 0xD0D0D0D0D0D0D0Dul);
    if (*(volatile unsigned long *) FRAME(0) != 0xD0D0D0D0D0D0D0Dul) {
        uart_puts("[FAIL] A backing-frame\r\n");
        all_ok = 0;
    }

    /* B: 2 MiB superpage round-trip at an interior offset. */
    RUN_CASE(WIN_S "li  t1, 0x02012340\n"
                   "li  t2, 0x2A2A2A2A2A2A2A2A\n" SREG " t2, 0(t1)\n"
                   "mv  t2, zero\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("B 2m-roundtrip", g_val, 0x2A2A2A2A2A2A2A2Aul);
    if (*(volatile unsigned long *) (FRAME_2M + 0x12340ul) != 0x2A2A2A2A2A2A2A2Aul) {
        uart_puts("[FAIL] B backing-frame\r\n");
        all_ok = 0;
    }

    /* C: 1 GiB identity leaf over DDR. */
    RUN_CASE(WIN_S "li  t1, 0x83000000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("C 1g-identity-load", g_val, 0x1919191919191919ul);

#if FROST_DDR_CAPACITY_LOG2_BYTES >= 32
    /* Map the final legal physical word through a distinct Sv39 VA. */
    RUN_CASE(WIN_S "li t1, 0x0040FFF8\n" LREG " t2, 0(t1)\n" WIN_END "la t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("C2 high-pa-translated-load", g_val, 0xA1A2A3A4A5A6A7A8ul);
    RUN_CASE(WIN_S "li t1, 0x0040FFF8\n"
                   "li t2, 0xB1B2B3B4B5B6B7B8\n" SREG " t2, 0(t1)\n" WIN_END);
    all_ok &= report3("C3 high-pa-translated-store", 11, 0, 0, 0);
    if (*(volatile unsigned long *) DDR_LAST_WORD != 0xB1B2B3B4B5B6B7B8ul) {
        uart_puts("[FAIL] C3 high-pa-backing-frame\r\n");
        all_ok = 0;
    }
#endif

    /* D1: store to R-only -> 15, mtval = VA. */
    RUN_CASE(WIN_S "li t1, 0x00401000\n" SREG " t2, 0(t1)");
    all_ok &= report3("D1 store-r-only", 15, VA_4K(1), 0, 0);

    /* D2: load from R-only ok. */
    RUN_CASE(WIN_S "li t1, 0x00401000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("D2 load-r-only", g_val, 0x1111111111111111ul);

    /* D3: U-page from S, SUM=0 -> 13. */
    RUN_CASE(WIN_S "li t1, 0x00403000\n" LREG " t2, 0(t1)");
    all_ok &= report3("D3 s-to-u-no-sum", 13, VA_4K(3), 0, 0);

    /* D4: U-page from S, SUM=1 -> value. */
    mstatus_set(MSTATUS_SUM);
    RUN_CASE(WIN_S "li t1, 0x00403000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("D4 s-to-u-sum", g_val, 0x3333333333333333ul);
    mstatus_clear(MSTATUS_SUM);

    /* D5: U-page from U -> value. */
    RUN_CASE(WIN_U "li t1, 0x00403000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("D5 u-to-u", g_val, 0x3333333333333333ul);

    /* D6: S-page from U -> 13. */
    RUN_CASE(WIN_U "li t1, 0x00400000\n" LREG " t2, 0(t1)");
    all_ok &= report3("D6 u-to-s-page", 13, VA_4K(0), 0, 0);

    /* E1: X-only load, MXR=0 -> 13. */
    RUN_CASE(WIN_S "li t1, 0x00404000\n" LREG " t2, 0(t1)");
    all_ok &= report3("E1 xonly-no-mxr", 13, VA_4K(4), 0, 0);

    /* E2: X-only load, MXR=1 -> value. */
    mstatus_set(MSTATUS_MXR);
    RUN_CASE(WIN_S "li t1, 0x00404000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("E2 xonly-mxr", g_val, 0x4444444444444444ul);
    mstatus_clear(MSTATUS_MXR);

    /* F1: A=0 load -> 13 (Svade). */
    RUN_CASE(WIN_S "li t1, 0x00405000\n" LREG " t2, 0(t1)");
    all_ok &= report3("F1 a0-load", 13, VA_4K(5), 0, 0);

    /* F2: D=0 load ok. */
    RUN_CASE(WIN_S "li t1, 0x00402000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("F2 d0-load", g_val, 0x2222222222222222ul);

    /* F3: D=0 store -> 15 (Svade). */
    RUN_CASE(WIN_S "li t1, 0x00402000\n" SREG " t2, 0(t1)");
    all_ok &= report3("F3 d0-store", 15, VA_4K(2), 0, 0);

    /* G1: V=0 -> 13. */
    RUN_CASE(WIN_S "li t1, 0x00406000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G1 v0", 13, VA_4K(6), 0, 0);

    /* G2: W&!R -> 13. */
    RUN_CASE(WIN_S "li t1, 0x00407000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G2 w-not-r", 13, VA_4K(7), 0, 0);

    /* G3: reserved high bit -> 13. */
    RUN_CASE(WIN_S "li t1, 0x00408000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G3 reserved-bit", 13, VA_4K(8), 0, 0);

    /* G4: misaligned 2 MiB superpage -> 13. */
    RUN_CASE(WIN_S "li t1, 0x02200000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G4 misaligned-superpage", 13, VA_2M_MISALIGNED, 0, 0);

    /* G5: non-leaf at level 0 -> 13. */
    RUN_CASE(WIN_S "li t1, 0x0040A000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G5 nonleaf-l0", 13, VA_4K(10), 0, 0);

    /* G6-G8: a level-1 pointer with A, D, or U set -> 13. Each VA reaches
     * L0 A's R-only leaf [1], so a walker that ignored the reserved bits
     * would load FRAME(1). */
    RUN_CASE(WIN_S "li t1, 0x02601000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G6 nonleaf-a", 13, 0x02601000ul, 0, 0);
    RUN_CASE(WIN_S "li t1, 0x02801000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G7 nonleaf-d", 13, 0x02801000ul, 0, 0);
    RUN_CASE(WIN_S "li t1, 0x02A01000\n" LREG " t2, 0(t1)");
    all_ok &= report3("G8 nonleaf-u", 13, 0x02A01000ul, 0, 0);

    /* G9: a level-1 pointer with G set is legal -> FRAME(1)'s value. */
    RUN_CASE(WIN_S "li t1, 0x02C01000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("G9 nonleaf-g", g_val, 0x1111111111111111ul);

    /* H1: out-of-map leaf, load -> 5. */
    RUN_CASE(WIN_S "li t1, 0x00409000\n" LREG " t2, 0(t1)");
    all_ok &= report3("H1 leaf-above-map-load", 5, VA_4K(9), 0, 0);

    /* H2: out-of-map leaf, store -> 7. */
    RUN_CASE(WIN_S "li t1, 0x00409000\n" SREG " t2, 0(t1)");
    all_ok &= report3("H2 leaf-above-map-store", 7, VA_4K(9), 0, 0);

    /* I1: bad interior pointer (BRAM), load -> 5. */
    RUN_CASE(WIN_S "li t1, 0x40000000\n" LREG " t2, 0(t1)");
    all_ok &= report3("I1 walker-pma-load", 5, VA_BADPTR, 0, 0);

    /* I2: bad interior pointer, store -> 7. */
    RUN_CASE(WIN_S "li t1, 0x40000000\n" SREG " t2, 0(t1)");
    all_ok &= report3("I2 walker-pma-store", 7, VA_BADPTR, 0, 0);

    /* I3/I4: page-table walk at the raw DDR end must access-fault before
     * any PA-width cast can alias a lower page-table page. */
    RUN_CASE("sfence.vma\n" WIN_S "li t1, 0x100000000\n" LREG " t2, 0(t1)");
    all_ok &= report3("I3 walker-ddr-end-load", 5, VA_BAD_DDR_PTR, 0, 0);
    RUN_CASE("sfence.vma\n" WIN_S "li t1, 0x100000000\n" SREG " t2, 0(t1)");
    all_ok &= report3("I4 walker-ddr-end-store", 7, VA_BAD_DDR_PTR, 0, 0);

    /* J: non-canonical VA -> 13, mtval = the full VA (no walk). */
    RUN_CASE(WIN_S "li t1, 0x0100000000000000\n" LREG " t2, 0(t1)");
    all_ok &= report3("J non-canonical", 13, 0x0100000000000000ul, 0, 0);

    /* K: sfence visibility. Rewrite L0[12] to FRAME(14), sfence, then read. */
    *(volatile unsigned long *) (PT_L0_A + 12 * 8) =
        PTE_PPN(FRAME(14)) | PTE_V | PTE_R | PTE_W | PTE_A | PTE_D;
    sfence_vma();
    RUN_CASE(WIN_S "li t1, 0x0040C000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("K sfence-visibility", g_val, 0xBBBBBBBBBBBBBBBBul);

    /* L: satp switch to root B retargets VA_4K(0) with no sfence. */
    write_satp(SATP_SV39 | (PT_ROOT_B >> 12));
    RUN_CASE(WIN_S "li t1, 0x00400000\n" LREG " t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG
                   " t2, 0(t1)");
    all_ok &= report_val("L satp-switch", g_val, 0xBBBBBBBBBBBBBBBBul);
    write_satp(SATP_SV39 | (PT_ROOT_A >> 12));

    /* M1: translated LR/SC round-trip on an R/W page. SC must succeed. */
    RUN_CASE(WIN_S "li  t1, 0x0040D000\n"
                   "lr.d t2, (t1)\n"
                   "addi t2, t2, 1\n"
                   "sc.d t3, t2, (t1)\n" WIN_END "la  t1, g_val\n" SREG " t3, 0(t1)");
    all_ok &= report_val("M1 lrsc-success", g_val, 0);
    if (*(volatile unsigned long *) FRAME(13) != 0x5150515051505151ul) {
        uart_puts("[FAIL] M1 backing-frame\r\n");
        all_ok = 0;
    }

    /* M2: SC to an R-only page must translate and fault (15), even without
     * a reservation. Permission faults cannot be replaced by SC failure. */
    RUN_CASE(WIN_S "li t1, 0x00401000\n"
                   "sc.d t3, t2, (t1)");
    all_ok &= report3("M2 sc-page-fault", 15, VA_4K(1), 0, 0);

    /* N1: AMO round-trip on R/W. */
    RUN_CASE(WIN_S "li  t1, 0x00400000\n"
                   "li  t2, 5\n"
                   "amoadd.d t3, t2, (t1)\n" WIN_END "la  t1, g_val\n" SREG " t3, 0(t1)");
    all_ok &= report_val("N1 amo-roundtrip", g_val, 0xD0D0D0D0D0D0D0Dul);
    if (*(volatile unsigned long *) FRAME(0) != 0xD0D0D0D0D0D0D12ul) {
        uart_puts("[FAIL] N1 backing-frame\r\n");
        all_ok = 0;
    }

    /* N2: AMO to R-only -> 15. */
    RUN_CASE(WIN_S "li t1, 0x00401000\n"
                   "amoadd.d t3, t2, (t1)");
    all_ok &= report3("N2 amo-page-fault", 15, VA_4K(1), 0, 0);

    /* O: device page through translation. Reads mtime via VA_4K(11)+0x10. */
    RUN_CASE(WIN_S "li t1, 0x0040B010\n"
                   "lw  t2, 0(t1)\n" WIN_END "la  t1, g_val\n" SREG " t2, 0(t1)");
    {
        int o_ok = (g_cause == 11ul);
        uart_puts(o_ok ? "[PASS] " : "[FAIL] ");
        uart_puts("O device-page cause=");
        uart_hex(g_cause);
        uart_puts(" mtime=");
        uart_hex(g_val);
        uart_puts("\r\n");
        all_ok &= o_ok;
    }

    /* P1: misaligned SC (translation off) -> 6, mtval exact. */
    RUN_CASE("li  t1, 0x81103002\n"
             "sc.w t3, t2, (t1)");
    all_ok &= report3("P1 misaligned-sc", 6, 0x81103002ul, 0, 0);

    /* P2: misaligned AMO (translation off) -> 6, mtval exact. */
    RUN_CASE("li  t1, 0x81103002\n"
             "amoadd.w t3, t2, (t1)");
    all_ok &= report3("P2 misaligned-amo", 6, 0x81103002ul, 0, 0);

    /* W: a NULL-terminated list trains the loop branch taken. At exit,
     * wrong-path accesses to NULL+16/32/136 start refused walks. The store
     * variant loads NULL+16 and stores NULL+32. The correct-path base is
     * loaded before the loop, so the accesses right after the exit branch
     * reuse those ROB tags; they must keep their own addresses and data
     * without a fault. An access issued during recovery must not survive the flush.
     * Vary list lengths and repeats to shift issue timing. A 64-step cap
     * records a runaway cursor in g_val; success reaches ecall (cause 11). */
    int w_all_ok = 1;
    for (int n = 1; n <= 6; n++) {
        for (int rep = 0; rep < 3; rep++) {
            volatile unsigned long *zl = (volatile unsigned long *) (FRAME(0) + 0x100);
            unsigned long end_va = VA_4K(0) + 0x100 + 16ul * (unsigned long) n;
            for (int i = 0; i < n; i++) {
                zl[2 * i] = VA_4K(0) + 0x800; /* zone VA */
                zl[2 * i + 1] = (unsigned long) i;
            }
            zl[2 * n] = 0;
            zl[2 * n + 1] = 0;
            g_val = 0;
            RUN_CASE(WIN_S "li   t0, 0x00400100\n"
                           "li   t3, 0x00400800\n"
                           "li   t4, 64\n"
                           "ld   t1, 0(t0)\n"
                           "beqz t1, 6f\n"
                           "5:\n"
                           "ld   t2, 16(t1)\n"
                           "ld   t2, 32(t1)\n"
                           "ld   t2, 136(t1)\n"
                           "addi t0, t0, 16\n"
                           "addi t4, t4, -1\n"
                           "beqz t4, 7f\n"
                           "ld   t1, 0(t0)\n"
                           "bnez t1, 5b\n"
                           "6:\n"
                           "ld   t2, 0(t3)\n"
                           "ld   t2, 8(t3)\n"
                           "ld   t2, 16(t3)\n"
                           "ld   t2, 24(t3)\n" WIN_END "j    8f\n"
                           "7:\n" WIN_END "la   t1, g_val\n"
                           "sd   t0, 0(t1)\n"
                           "8:\n");
            {
                int w_ok = (g_cause == 11ul) && (g_val == 0);
                if (!w_ok) {
                    uart_puts("[FAIL] W load n=");
                    uart_hex((unsigned long) n);
                    uart_puts(" rep=");
                    uart_hex((unsigned long) rep);
                    uart_puts(" cause=");
                    uart_hex(g_cause);
                    uart_puts(" mtval=");
                    uart_hex(g_tval);
                    uart_puts(" mepc=");
                    uart_hex(g_epc);
                    uart_puts(" runaway_cursor=");
                    uart_hex(g_val);
                    uart_puts("\r\n");
                }
                w_all_ok &= w_ok;
            }
            /* The squashed load at NULL+16 occupies the translation stage; the
             * store at NULL+32 issues during recovery. Correct-path accesses
             * reuse those tags: load +0x100, store the cursor at +0x108, then
             * store t1=0 at +0x110 in VA_4K(13).
             * Flush the DTLB first and use a page untouched by the loop.
             * Otherwise early store prefill could hit three cycles after
             * dispatch, ahead of the refused walk, hiding the fault leak.
             * A leak produces cause 15 with mtval=0x20. */
            g_val = 0;
            *(volatile unsigned long *) (FRAME(13) + 0x100) = 0x0D0D0D0D0D0D0D0Dul;
            *(volatile unsigned long *) (FRAME(13) + 0x108) = 0;
            *(volatile unsigned long *) (FRAME(13) + 0x110) = 0x0E0E0E0E0E0E0E0Eul;
            RUN_CASE("sfence.vma\n" WIN_S "li   t0, 0x00400100\n"
                     "li   t3, 0x0040D100\n"
                     "li   t2, 0x5a5a\n"
                     "li   t4, 64\n"
                     "ld   t1, 0(t0)\n"
                     "beqz t1, 6f\n"
                     "5:\n"
                     "ld   zero, 16(t1)\n"
                     "sd   t2, 32(t1)\n"
                     "addi t0, t0, 16\n"
                     "addi t4, t4, -1\n"
                     "beqz t4, 7f\n"
                     "ld   t1, 0(t0)\n"
                     "bnez t1, 5b\n"
                     "6:\n"
                     "ld   t4, 0(t3)\n"
                     "sd   t0, 8(t3)\n"
                     "sd   t1, 16(t3)\n"
                     "ld   t2, 8(t3)\n" WIN_END "j    8f\n"
                     "7:\n" WIN_END "la   t1, g_val\n"
                     "sd   t0, 0(t1)\n"
                     "8:\n");
            {
                unsigned long s0v = *(volatile unsigned long *) (FRAME(13) + 0x108);
                unsigned long s1v = *(volatile unsigned long *) (FRAME(13) + 0x110);
                int w_ok = (g_cause == 11ul) && (g_val == 0) && (s0v == end_va) && (s1v == 0);
                if (!w_ok) {
                    uart_puts("[FAIL] W store n=");
                    uart_hex((unsigned long) n);
                    uart_puts(" rep=");
                    uart_hex((unsigned long) rep);
                    uart_puts(" cause=");
                    uart_hex(g_cause);
                    uart_puts(" mtval=");
                    uart_hex(g_tval);
                    uart_puts(" mepc=");
                    uart_hex(g_epc);
                    uart_puts(" mem=");
                    uart_hex(s0v);
                    uart_putc(' ');
                    uart_hex(s1v);
                    uart_puts(" want=");
                    uart_hex(end_va);
                    uart_puts("\r\n");
                }
                w_all_ok &= w_ok;
            }
        }
    }
    uart_puts(w_all_ok ? "[PASS] W wrong-path translated loads/stores\r\n"
                       : "[FAIL] W wrong-path translated loads/stores (see above)\r\n");
    all_ok &= w_all_ok;

    /* R: atomics through device mappings fault with the VA in mtval. The
     * target is the UART RX status word (+0x24), which a read does not
     * change. The walk cases start with an sfence. Setting MPRV also
     * invalidates the DTLB, so the hit cases load through the leaf first,
     * inside the same window. */
    RUN_CASE("sfence.vma\n" WIN_S "li   t1, 0x0040B024\n"
             "amoor.w t3, zero, (t1)");
    all_ok &= report3("R1 device-amo-walk", 7, VA_4K(11) + 0x24, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0x0040B024\n"
                   "lw   t2, 0(t1)\n"
                   "amoor.w t3, zero, (t1)");
    all_ok &= report3("R2 device-amo-hit", 7, VA_4K(11) + 0x24, 0, 0);
    RUN_CASE("sfence.vma\n" WIN_S "li   t1, 0x0040B024\n"
             "lr.w t3, (t1)");
    all_ok &= report3("R3 device-lr-walk", 5, VA_4K(11) + 0x24, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0x0040B024\n"
                   "lw   t2, 0(t1)\n"
                   "lr.w t3, (t1)");
    all_ok &= report3("R4 device-lr-hit", 5, VA_4K(11) + 0x24, 0, 0);
    RUN_CASE("sfence.vma\n" WIN_S "li   t1, 0x0040B024\n"
             "sc.w t3, t2, (t1)");
    all_ok &= report3("R5 device-sc-walk", 7, VA_4K(11) + 0x24, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0x0040B024\n"
                   "lw   t2, 0(t1)\n"
                   "sc.w t3, t2, (t1)");
    all_ok &= report3("R6 device-sc-hit", 7, VA_4K(11) + 0x24, 0, 0);
    RUN_CASE("sfence.vma\n" WIN_S "li   t1, 0x02400024\n"
             "amoor.w t3, zero, (t1)");
    all_ok &= report3("R7 device-amo-2m", 7, VA_2M_DEVICE + 0x24, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0xC0000024\n"
                   "lw   t2, 0(t1)\n"
                   "amoor.w t3, zero, (t1)");
    all_ok &= report3("R8 device-amo-1g-hit", 7, VA_1G_DEVICE + 0x24, 0, 0);

    /* X: leaves onto unserved device addresses. The 4 KiB page at
     * VA_4K(14) maps PA 0x4010_0000, where every access faults, so it is
     * checked on the walk only. The superpage cases load a served register
     * through the leaf first (mtime, an APLIC source configuration), so the faulting
     * access hits the DTLB. */
    RUN_CASE("sfence.vma\n" WIN_S "li   t1, 0x0040E000\n" LREG " t2, 0(t1)");
    all_ok &= report3("X1 unserved-4k-load", 5, VA_4K(14), 0, 0);
    RUN_CASE("sfence.vma\n" WIN_S "li   t1, 0x0040E008\n" SREG " t2, 0(t1)");
    all_ok &= report3("X2 unserved-4k-store", 7, VA_4K(14) + 8, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0x02400010\n"
                   "lw   t2, 0(t1)\n"
                   "li   t1, 0x02431000\n" LREG " t2, 0(t1)");
    all_ok &= report3("X3 unserved-2m-load-hit", 5, VA_2M_DEVICE + 0x31000, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0x02400010\n"
                   "lw   t2, 0(t1)\n"
                   "li   t1, 0x02500000\n" SREG " t2, 0(t1)");
    all_ok &= report3("X4 unserved-2m-store-hit", 7, VA_2M_DEVICE + 0x100000, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0xC4000004\n"
                   "lw   t2, 0(t1)\n"
                   "li   t1, 0xC4400000\n"
                   "lw   t2, 0(t1)");
    all_ok &= report3("X5 unserved-1g-load-hit", 5, VA_1G_DEVICE + 0x4400000, 0, 0);
    RUN_CASE(WIN_S "li   t1, 0xC0000010\n"
                   "lw   t2, 0(t1)\n"
                   "li   t1, 0xC0031000\n"
                   "sw   t2, 0(t1)");
    all_ok &= report3("X6 unserved-1g-store-hit", 7, VA_1G_DEVICE + 0x31000, 0, 0);
    RUN_CASE("sfence.vma\n" WIN_S "li   t1, 0xFFFFFFF8\n" LREG " t2, 0(t1)");
    all_ok &= report3("X7 unserved-1g-load-walk", 5, 0xFFFFFFF8ul, 0, 0);

    all_ok &= check_device_store(0);
    all_ok &= check_device_store(1);
    RUN_CASE(WIN_S "li t1, 0x0041001c\n"
                   "sw zero, 0(t1)");
    all_ok &= report3("X10 read-only device-hole store", 15, VA_4K(16) + 0x1c, 0, 0);

    /* Turn translation off before the exit path. */
    write_satp(0);

    uart_puts(all_ok ? "\r\n<<PASS>>\r\n" : "\r\n<<FAIL>>\r\n");
    for (;;) {
    }
    return 0;
}
