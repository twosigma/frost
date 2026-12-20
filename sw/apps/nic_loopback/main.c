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
 * NIC loopback test (hw/rtl/peripherals/nic, sw/lib/include/nic.h).
 *
 * Compare every received byte and check guards on both sides of the frame. Use
 * MAC_LOOPBACK with a shared MAC clock and PMA_LOOPBACK with independent
 * transceiver clocks; select_loopback explains the clock constraint.
 *
 * Print <<PASS>> or <<FAIL>>. Rings and buffers use fixed DDR addresses above
 * the program image in either memory configuration.
 */
#include <stdint.h>

#include "aplic.h"
#include "csr.h"
#include "nic.h"
#include "trap.h"
#include "uart.h"

#ifndef NIC_CMO_LOOPBACK
#define NIC_CMO_LOOPBACK 0
#endif

#ifndef MCAUSE_INTERRUPT_BIT
#define MCAUSE_INTERRUPT_BIT (1ul << 63)
#endif

/* Polling budgets count loop iterations: register waits read MMIO, and
 * descriptor and interrupt-flag waits poll memory. Short waits fit the
 * simulation budget. With CLK_SHARED = 0, reset, CDR and block lock
 * take hundreds of milliseconds; WAIT_LINK_TRANSCEIVER allows seconds at
 * 161 or 322 MHz. */
#define WAIT_READY 4000u
#define WAIT_CARRIER 12000u
#define WAIT_LINK_TRANSCEIVER 20000000u
#define WAIT_DD 40000u
#define WAIT_IRQ 4000u

/* Bring-up's enable gets at most this many CTRL writes with a transceiver and
 * one where the MAC clock is shared (bringup). */
#define ENABLE_TRIES_TRANSCEIVER 3u

/* Rings and buffers 24 MiB into cached DDR, above every image. */
#define DDR_SCRATCH 0x81800000u
#define RX_LOG2 4u
#define TX_LOG2 4u
#define ENTRIES 16u
#define BUF_STRIDE 0x4000u /* 16 KiB per buffer: a jumbo frame with room */
#define RX_BUF_LEN 9216u
#define RX_PREFIX_GUARD 16
#define RX_SUFFIX_GUARD 32
#define RX_ALIGNMENTS 7u
#define RX_STEP 9u
_Static_assert(RX_PREFIX_GUARD + (RX_ALIGNMENTS - 1u) * RX_STEP + RX_BUF_LEN + RX_SUFFIX_GUARD <
                   BUF_STRIDE,
               "guarded RX buffer must fit in its slot");
static volatile struct nic_desc *const rx_ring = (volatile struct nic_desc *) (DDR_SCRATCH);
static volatile struct nic_desc *const tx_ring =
    (volatile struct nic_desc *) (DDR_SCRATCH + 0x1000u);
#define RX_BUF(i) (DDR_SCRATCH + 0x10000u + BUF_STRIDE * (i))
#define TX_BUF(i) (DDR_SCRATCH + 0x50000u + BUF_STRIDE * (i))

static const uint8_t station[6] = {0x02, 0x11, 0x22, 0x33, 0x44, 0x55};
static const uint8_t other[6] = {0x02, 0xAA, 0xBB, 0xCC, 0xDD, 0xEE};

#if NIC_CMO_LOOPBACK
static const uint32_t frame_lengths[] = {120u, 224u, 336u, 448u, 640u, 896u, 1152u, 1518u};
#else
static const uint32_t frame_lengths[] = {60u, 61u, 100u, 1518u, 9000u, 20u, 200u, 64u};
#endif
#define FRAME_COUNT (sizeof(frame_lengths) / sizeof(frame_lengths[0]))
static const uint32_t moderation_lengths[] = {80u, 81u, 82u};
#define IRQ_LEN 300u
#define STATION_LEN 130u
#define PROMISC_LEN 140u
#define RESET_LEN 2000u
#define RESTART_LEN 500u

static uint32_t g_failures;
static uint32_t g_rx_posted, g_rx_reaped, g_tx_posted;
/* select_loopback sets the clock mode, PHY_CTRL loopback bit, wait budgets
 * and retry count. The loopback bit must survive RESET. */
static int g_transceiver;
static uint32_t g_loopback_ctrl;
static uint32_t g_wait_link_ready, g_wait_carrier, g_enable_tries;
volatile uint32_t g_irq_count;
volatile uint32_t g_irq_seen; /* IRQ_STATUS bits seen by the handler */
volatile uint32_t g_spurious;

static void check(const char *name, int ok)
{
    if (ok) {
        uart_printf("%s OK\n", name);
    } else {
        uart_printf("%s FAIL\n", name);
        g_failures++;
    }
}

static int wait_status(uint32_t mask, uint32_t value, uint32_t budget)
{
    while (budget--) {
        if ((nic_read(NIC_STATUS) & mask) == value)
            return 1;
    }
    return 0;
}

static int wait_dd(volatile struct nic_desc *d, uint32_t budget)
{
    while (budget--) {
        if (d->status & NIC_DESC_DD)
            return 1;
    }
    return 0;
}

static uint32_t rx_addr(uint32_t posted)
{
    return RX_BUF(posted % ENTRIES) + RX_PREFIX_GUARD + (posted % RX_ALIGNMENTS) * RX_STEP;
}

static uint32_t rx_length(uint32_t len)
{
    return len < 60u ? 60u : len; /* MAC padding */
}

static uint8_t guard_byte(uint32_t i, int off)
{
    return (uint8_t) (0xA5u ^ (i * 13u + off));
}

/* Seed only the 48 guard bytes, even for a jumbo frame. */
static void post_rx_with_guard(uint32_t expected_len)
{
    uint32_t i = g_rx_posted % ENTRIES;
    uint32_t addr = rx_addr(g_rx_posted);
    volatile uint8_t *buf = (volatile uint8_t *) (uintptr_t) addr;
    for (int off = -RX_PREFIX_GUARD; off < 0; off++)
        buf[off] = guard_byte(i, off);
    for (int off = 0; off < RX_SUFFIX_GUARD; off++)
        buf[expected_len + off] = guard_byte(i, expected_len + off);
    rx_ring[i].addr = addr;
    rx_ring[i].len = RX_BUF_LEN;
    rx_ring[i].status = 0;
    g_rx_posted++;
}

static void publish_rx(void)
{
    __asm__ volatile("fence w, o" ::: "memory"); /* guards and descriptors before the doorbell */
    nic_write(NIC_RX_TAIL, g_rx_posted % ENTRIES);
}

/* Byte i of the frame sent as (da, seed): the destination MAC, then a
 * pattern. */
static uint8_t frame_byte(uint32_t i, const uint8_t *da, uint32_t seed)
{
    return i < 6 ? da[i] : (uint8_t) (seed * 31u + i * 7u + (i >> 8));
}

static void fill_frame(uint8_t *buf, uint32_t len, const uint8_t *da, uint32_t seed)
{
    for (uint32_t i = 0; i < len; i++)
        buf[i] = frame_byte(i, da, seed);
}

static uint32_t send_tx(uint32_t len, const uint8_t *da, uint32_t seed)
{
    uint32_t i = g_tx_posted % ENTRIES;
    uint32_t addr = TX_BUF(i) + (g_tx_posted % 5u) * 3u;
    fill_frame((uint8_t *) (uintptr_t) addr, len, da, seed);
    tx_ring[i].addr = addr;
    tx_ring[i].len = len | NIC_TX_SOP | NIC_TX_EOP;
    tx_ring[i].status = 0;
    g_tx_posted++;
    __asm__ volatile("fence w, o" ::: "memory"); /* memory writes before the I/O doorbell */
    nic_write(NIC_TX_TAIL, g_tx_posted % ENTRIES);
#if NIC_CMO_LOOPBACK
    /* Clean progressively later sectors while DMA reads the transmitted frame. */
    const uintptr_t first_block = (uintptr_t) addr & ~(uintptr_t) 63;
    const uintptr_t target = first_block + (g_tx_posted - 1) * 64;
    for (unsigned repeat = 0; repeat < 20; repeat++) {
        __asm__ volatile(".insn i 0x0f, 2, x0, %0, 1" ::"r"(target) : "memory");
    }
#endif
    return i;
}

static int check_guard(const volatile uint8_t *buf, uint32_t i, int start, int size)
{
    for (int off = start; off < start + size; off++) {
        uint8_t got = buf[off];
        if (got != guard_byte(i, off)) {
            uart_printf("RX descriptor %u guard offset %d got %x want %x\n",
                        i,
                        off,
                        got,
                        guard_byte(i, off));
            return 0;
        }
    }
    return 1;
}

/* Reap the next RX descriptor and check that it holds the frame sent as
 * (len, da, seed). */
static int reap_rx(uint32_t len, const uint8_t *da, uint32_t seed, const char *what)
{
    uint32_t i = g_rx_reaped % ENTRIES;
    g_rx_reaped++;
    if (!wait_dd(&rx_ring[i], WAIT_DD)) {
        uart_printf("%s: RX descriptor %u never completed (status %x head %u)\n",
                    what,
                    i,
                    rx_ring[i].status,
                    nic_read(NIC_RX_HEAD));
        return 0;
    }
    uint32_t expected_len = rx_length(len);
    uint32_t status = rx_ring[i].status;
    if (status != (NIC_DESC_DD | expected_len)) {
        uart_printf("%s: RX status %x, expected %x\n", what, status, NIC_DESC_DD | expected_len);
        return 0;
    }
    __asm__ volatile("fence r, r" ::: "memory"); /* DD before the data */
    uint32_t addr = rx_addr(g_rx_reaped - 1u);
    if (rx_ring[i].addr != addr) {
        uart_printf("%s: RX descriptor %u address changed\n", what, i);
        return 0;
    }
    const volatile uint8_t *buf = (const volatile uint8_t *) (uintptr_t) addr;
    if (!check_guard(buf, i, -RX_PREFIX_GUARD, RX_PREFIX_GUARD) ||
        !check_guard(buf, i, expected_len, RX_SUFFIX_GUARD))
        return 0;
    for (uint32_t b = 0; b < expected_len; b++) {
        uint8_t w = b < len ? frame_byte(b, da, seed) : 0; /* the MAC pads with zeros */
        if (buf[b] != w) {
            uart_printf("%s: byte %u got %x want %x\n", what, b, buf[b], w);
            return 0;
        }
    }
    return 1;
}

/* The raw loopback inside the MAC wrapper feeds raw TX into the RX PCS with no
 * crossing logic, so it needs one clock shared by both MAC directions; with a
 * transceiver's independent clocks the transceiver loops back at its PMA. */
static void select_loopback(void)
{
    uint32_t phy_status = nic_read(NIC_PHY_STATUS);
    if (phy_status & NIC_PHY_STATUS_CLK_SHARED) {
        g_transceiver = 0;
        g_loopback_ctrl = NIC_PHY_CTRL_MAC_LOOPBACK;
        g_wait_link_ready = WAIT_READY;
        g_wait_carrier = WAIT_CARRIER;
        g_enable_tries = 1u;
    } else {
        g_transceiver = 1;
        g_loopback_ctrl = NIC_PHY_CTRL_PMA_LOOPBACK;
        g_wait_link_ready = WAIT_LINK_TRANSCEIVER;
        g_wait_carrier = WAIT_LINK_TRANSCEIVER;
        g_enable_tries = ENABLE_TRIES_TRANSCEIVER;
    }
    uart_printf("PHY_STATUS %x: PHY_CTRL loopback %x\n", phy_status, g_loopback_ctrl);
}

/* A PMA loopback change can restart the receiver after enable, dropping
 * READY. The NIC disables that direction but preserves ring registers and
 * HEAD. CARRIER stays down through the restart and returns after READY.
 * Re-enable ready directions, preserving PROMISC because non-RESET CTRL
 * writes reload it. Return 0 unless both directions are enabled. */
static int reenable_after_ready_loss(void)
{
    const uint32_t enables = NIC_CTRL_RX_EN | NIC_CTRL_TX_EN;
    uint32_t ctrl = nic_read(NIC_CTRL);
    uint32_t status = nic_read(NIC_STATUS);
    uint32_t lost = 0;
    if (!(ctrl & NIC_CTRL_RX_EN) && (status & NIC_STATUS_RX_READY))
        lost |= NIC_CTRL_RX_EN;
    if (!(ctrl & NIC_CTRL_TX_EN) && (status & NIC_STATUS_TX_READY))
        lost |= NIC_CTRL_TX_EN;
    if (lost) {
        nic_write(NIC_CTRL, enables | (ctrl & NIC_CTRL_PROMISC));
        ctrl = nic_read(NIC_CTRL);
        uart_printf("re-enabled %x after a READY loss: CTRL %x\n", lost, ctrl);
    }
    if ((ctrl & enables) != enables) {
        uart_printf("enable lost: CTRL %x STATUS %x\n", ctrl, nic_read(NIC_STATUS));
        return 0;
    }
    return 1;
}

static int bringup(int loopback)
{
    if (nic_read(NIC_ID) != NIC_ID_VALUE) {
        uart_printf("ID %x\n", nic_read(NIC_ID));
        return 0;
    }
    uart_printf("STATUS %x LINK %x\n", nic_read(NIC_STATUS), nic_read(NIC_LINK));
    if (!wait_status(NIC_STATUS_RX_READY | NIC_STATUS_TX_READY,
                     NIC_STATUS_RX_READY | NIC_STATUS_TX_READY,
                     g_wait_link_ready)) {
        uart_printf("not READY: STATUS %x LINK %x\n", nic_read(NIC_STATUS), nic_read(NIC_LINK));
        return 0;
    }
    if (loopback) {
        nic_write(NIC_PHY_CTRL, g_loopback_ctrl);
        nic_write(NIC_CTRL, NIC_CTRL_RESET);
        if (!wait_status(NIC_STATUS_RESET_BUSY, 0, WAIT_READY)) {
            uart_printf("RESET stuck: %x\n", nic_read(NIC_STATUS));
            return 0;
        }
        if (!wait_status(NIC_STATUS_RX_READY | NIC_STATUS_TX_READY,
                         NIC_STATUS_RX_READY | NIC_STATUS_TX_READY,
                         g_wait_link_ready)) {
            uart_printf("not READY after RESET: %x\n", nic_read(NIC_STATUS));
            return 0;
        }
    }
    nic_write(NIC_MAC_LO,
              (uint32_t) station[0] | ((uint32_t) station[1] << 8) | ((uint32_t) station[2] << 16) |
                  ((uint32_t) station[3] << 24));
    nic_write(NIC_MAC_HI, (uint32_t) station[4] | ((uint32_t) station[5] << 8));
    nic_write(NIC_RX_BASE, (uint32_t) (uintptr_t) rx_ring);
    nic_write(NIC_RX_SIZE, RX_LOG2);
    nic_write(NIC_TX_BASE, (uint32_t) (uintptr_t) tx_ring);
    nic_write(NIC_TX_SIZE, TX_LOG2);
    g_rx_posted = 0;
    g_rx_reaped = 0;
    g_tx_posted = 0;
    if (loopback) {
        for (uint32_t k = 0; k < FRAME_COUNT; k++)
            post_rx_with_guard(rx_length(frame_lengths[k]));
        if (!NIC_CMO_LOOPBACK) {
            /* In receive order, omitting the unicast dropped by the filter. */
            post_rx_with_guard(IRQ_LEN);
            for (uint32_t k = 0; k < 3; k++)
                post_rx_with_guard(moderation_lengths[k]);
            post_rx_with_guard(STATION_LEN);
            post_rx_with_guard(PROMISC_LEN);
            post_rx_with_guard(RESET_LEN);
        }
    } else {
        post_rx_with_guard(RESTART_LEN);
    }
    /* Keep the ring one slot short of full even on the shorter runs.
     * Unused descriptors have no expected frame, so guard their capacity. */
    while (g_rx_posted < ENTRIES - 1u)
        post_rx_with_guard(RX_BUF_LEN);
    publish_rx();
    nic_write(NIC_RX_ITR, 0);
    nic_write(NIC_TX_ITR, 0);
    nic_write(NIC_IRQ_STATUS, NIC_IRQ_RX | NIC_IRQ_TX | NIC_IRQ_RX_DROP | NIC_IRQ_DESC_ERR);
    /* Enable requires READY and a valid ring. A PMA loopback restart can
     * drop READY after the wait above; retry when READY returns, up to
     * g_enable_tries writes. A shared MAC clock gets one attempt. */
    const uint32_t enables = NIC_CTRL_RX_EN | NIC_CTRL_TX_EN;
    const uint32_t ready = NIC_STATUS_RX_READY | NIC_STATUS_TX_READY;
    nic_write(NIC_CTRL, enables);
    for (uint32_t tries = 1u; (nic_read(NIC_CTRL) & enables) != enables; tries++) {
        if (tries >= g_enable_tries || !wait_status(ready, ready, g_wait_link_ready)) {
            uart_printf(
                "enable refused: CTRL %x STATUS %x\n", nic_read(NIC_CTRL), nic_read(NIC_STATUS));
            return 0;
        }
        nic_write(NIC_CTRL, enables);
    }
    if (loopback) {
        uint32_t budget = g_wait_carrier;
        while (budget-- && !(nic_read(NIC_LINK) & NIC_LINK_CARRIER))
            ;
        if (!(nic_read(NIC_LINK) & NIC_LINK_CARRIER)) {
            uart_printf("no carrier: LINK %x\n", nic_read(NIC_LINK));
            return 0;
        }
        if (g_transceiver && !reenable_after_ready_loss())
            return 0;
    }
    return 1;
}

/* ---- Loopback frame sizes and padding ---- */
static void test_frames(void)
{
    int ok = 1;
    uint32_t bytes = 0;
    for (uint32_t k = 0; k < FRAME_COUNT; k++) {
        uint64_t t0 = rdmtime();
        uint32_t idx = send_tx(frame_lengths[k], station, k + 1u);
        int got = reap_rx(frame_lengths[k], station, k + 1u, "frames");
        /* Elapsed mtime ticks include frame preparation, transmission,
         * reception and byte checks. */
        uart_printf("frame %u bytes: %u ticks\n", frame_lengths[k], (uint32_t) (rdmtime() - t0));
        if (!got)
            ok = 0;
        if (!wait_dd(&tx_ring[idx], WAIT_DD) || tx_ring[idx].status != NIC_DESC_DD) {
            uart_printf("frames: TX descriptor %u status %x\n", idx, tx_ring[idx].status);
            ok = 0;
        }
        bytes += frame_lengths[k];
    }
    uint32_t n = FRAME_COUNT;
    if (nic_read_counter(NIC_CNT_TX_FRAMES) != n || nic_read_counter(NIC_CNT_RX_FRAMES) != n ||
        nic_read_counter(NIC_CNT_TX_BYTES) != bytes) {
        uart_printf("frames: counters tx %u rx %u bytes %u\n",
                    (uint32_t) nic_read_counter(NIC_CNT_TX_FRAMES),
                    (uint32_t) nic_read_counter(NIC_CNT_RX_FRAMES),
                    (uint32_t) nic_read_counter(NIC_CNT_TX_BYTES));
        ok = 0;
    }
    if (nic_read(NIC_RX_HEAD) != n || nic_read(NIC_TX_HEAD) != n)
        ok = 0;
    check("frames", ok);
}

/* ---- interrupts: completions and LINK through the APLIC ---- */
__attribute__((noinline, used)) void nic_irq_c(void)
{
    uint32_t claim = aplic_claim_machine();
    if (claim == NIC_APLIC_SOURCE) {
        uint32_t status = nic_read(NIC_IRQ_STATUS);
        g_irq_seen |= status;
        g_irq_count++;
        nic_write(NIC_IRQ_STATUS, status); /* acknowledge before any scan */
        (void) nic_read(NIC_IRQ_STATUS);
    } else {
        g_spurious++;
    }
}

__attribute__((naked, aligned(4))) static void nic_irq_entry(void)
{
    __asm__ volatile("addi sp, sp, -128\n"
                     "sd ra, 0(sp)\n sd t0, 8(sp)\n sd t1, 16(sp)\n sd t2, 24(sp)\n"
                     "sd a0, 32(sp)\n sd a1, 40(sp)\n sd a2, 48(sp)\n sd a3, 56(sp)\n"
                     "sd a4, 64(sp)\n sd a5, 72(sp)\n sd a6, 80(sp)\n sd a7, 88(sp)\n"
                     "sd t3, 96(sp)\n sd t4, 104(sp)\n sd t5, 112(sp)\n sd t6, 120(sp)\n"
                     "csrr t0, mcause\n"
                     "bgez t0, 1f\n"
                     "call nic_irq_c\n"
                     "j 2f\n"
                     "1:\n"
                     "la t0, g_spurious\n lw t1, 0(t0)\n addi t1, t1, 1\n sw t1, 0(t0)\n"
                     "csrr t0, mepc\n addi t0, t0, 4\n csrw mepc, t0\n"
                     "2:\n"
                     "ld ra, 0(sp)\n ld t0, 8(sp)\n ld t1, 16(sp)\n ld t2, 24(sp)\n"
                     "ld a0, 32(sp)\n ld a1, 40(sp)\n ld a2, 48(sp)\n ld a3, 56(sp)\n"
                     "ld a4, 64(sp)\n ld a5, 72(sp)\n ld a6, 80(sp)\n ld a7, 88(sp)\n"
                     "ld t3, 96(sp)\n ld t4, 104(sp)\n ld t5, 112(sp)\n ld t6, 120(sp)\n"
                     "addi sp, sp, 128\n"
                     "mret\n");
}

static void test_irq(void)
{
    int ok = 1;
    g_irq_count = 0;
    g_irq_seen = 0;
    g_spurious = 0;
    /* The carrier came up during bring-up: the LINK latch is set. */
    if (!(nic_read(NIC_IRQ_STATUS) & NIC_IRQ_LINK)) {
        uart_printf("irq: no LINK latch after bring-up (%x)\n", nic_read(NIC_IRQ_STATUS));
        ok = 0;
    }
    set_trap_handler(&nic_irq_entry);
    if (!aplic_enable_machine_source(NIC_APLIC_SOURCE)) {
        check("irq: APLIC source setup", 0);
        return;
    }
    nic_write(NIC_IRQ_STATUS, NIC_IRQ_ALL);
    nic_write(NIC_IRQ_MASK, NIC_IRQ_RX | NIC_IRQ_TX);
    enable_external_interrupt();
    enable_interrupts();
    send_tx(IRQ_LEN, station, 77u);
    if (!reap_rx(IRQ_LEN, station, 77u, "irq"))
        ok = 0;
    uint32_t budget = WAIT_IRQ;
    while (budget-- && (g_irq_seen & (NIC_IRQ_RX | NIC_IRQ_TX)) != (NIC_IRQ_RX | NIC_IRQ_TX))
        ;
    if ((g_irq_seen & (NIC_IRQ_RX | NIC_IRQ_TX)) != (NIC_IRQ_RX | NIC_IRQ_TX)) {
        uart_printf(
            "irq: seen %x count %u status %x\n", g_irq_seen, g_irq_count, nic_read(NIC_IRQ_STATUS));
        ok = 0;
    }
    /* Moderation: RX raises after three completions, none before. */
    nic_write(NIC_RX_ITR, NIC_ITR(0xFFFF, 3));
    nic_write(NIC_IRQ_MASK, NIC_IRQ_RX);
    g_irq_seen = 0;
    send_tx(moderation_lengths[0], station, 1u);
    if (!reap_rx(moderation_lengths[0], station, 1u, "moderation"))
        ok = 0;
    send_tx(moderation_lengths[1], station, 2u);
    if (!reap_rx(moderation_lengths[1], station, 2u, "moderation"))
        ok = 0;
    uint64_t t_wait = rdmtime();
    /* Long enough for an early raise to show, well inside the 0xFFFF-tick deadline. */
    while (rdmtime() - t_wait < 400u)
        ;
    if (g_irq_seen & NIC_IRQ_RX) {
        uart_printf("moderation: RX raised after two completions\n");
        ok = 0;
    }
    send_tx(moderation_lengths[2], station, 3u);
    if (!reap_rx(moderation_lengths[2], station, 3u, "moderation"))
        ok = 0;
    budget = WAIT_IRQ;
    while (budget-- && !(g_irq_seen & NIC_IRQ_RX))
        ;
    if (!(g_irq_seen & NIC_IRQ_RX)) {
        uart_printf("moderation: no RX interrupt after three completions\n");
        ok = 0;
    }
    disable_interrupts();
    aplic_disable_machine_source(NIC_APLIC_SOURCE);
    nic_write(NIC_IRQ_MASK, 0);
    nic_write(NIC_RX_ITR, 0);
    check("irq", ok && g_spurious == 0);
}

/* ---- filter: another station's unicast is dropped, counted, not delivered ---- */
static void test_filter(void)
{
    int ok = 1;
    uint32_t filtered = (uint32_t) nic_read_counter(NIC_CNT_RX_FILTERED);
    uint32_t idx = send_tx(120u, other, 5u);
    if (!wait_dd(&tx_ring[idx], WAIT_DD))
        ok = 0;
    uint32_t budget = WAIT_IRQ;
    while (budget-- && nic_read_counter(NIC_CNT_RX_FILTERED) == filtered)
        ;
    if (nic_read_counter(NIC_CNT_RX_FILTERED) != filtered + 1u) {
        uart_printf("filter: filtered count %u\n",
                    (uint32_t) nic_read_counter(NIC_CNT_RX_FILTERED));
        ok = 0;
    }
    if (!(nic_read(NIC_IRQ_STATUS) & NIC_IRQ_RX_DROP))
        ok = 0;
    nic_write(NIC_IRQ_STATUS, NIC_IRQ_RX_DROP);
    /* The next RX descriptor is untouched: a station frame lands in it. */
    send_tx(STATION_LEN, station, 6u);
    if (!reap_rx(STATION_LEN, station, 6u, "filter"))
        ok = 0;
    /* Promiscuous: the other unicast is delivered. */
    nic_write(NIC_CTRL, NIC_CTRL_RX_EN | NIC_CTRL_TX_EN | NIC_CTRL_PROMISC);
    send_tx(PROMISC_LEN, other, 8u);
    if (!reap_rx(PROMISC_LEN, other, 8u, "promisc"))
        ok = 0;
    nic_write(NIC_CTRL, NIC_CTRL_RX_EN | NIC_CTRL_TX_EN);
    check("filter", ok);
}

/* ---- RESET in the middle of traffic, then a clean restart ---- */
static void test_reset(void)
{
    int ok = 1;
    /* Exceed the available RX descriptors so frames remain in the FIFO and
     * MAC when the RX ring runs dry. */
    post_rx_with_guard(RESET_LEN);
    post_rx_with_guard(RESET_LEN);
    publish_rx();
    uint32_t available = g_rx_posted - g_rx_reaped;
    for (uint32_t k = 0; k < available + 3u; k++)
        send_tx(RESET_LEN, station, 40u + k);
    if (!reap_rx(RESET_LEN, station, 40u, "reset"))
        ok = 0;
    nic_write(NIC_CTRL, NIC_CTRL_RESET);
    if (!wait_status(NIC_STATUS_RESET_BUSY, 0, WAIT_READY)) {
        uart_printf("reset: busy never cleared: %x\n", nic_read(NIC_STATUS));
        ok = 0;
    }
    if (nic_read(NIC_CTRL) & (NIC_CTRL_RX_EN | NIC_CTRL_TX_EN))
        ok = 0;
    if (nic_read(NIC_RX_BASE) != 0 || nic_read(NIC_TX_HEAD) != 0 ||
        nic_read_counter(NIC_CNT_RX_FRAMES) != 0)
        ok = 0;
    if (nic_read(NIC_PHY_CTRL) != g_loopback_ctrl)
        ok = 0;
    /* The LINK interrupt: RESET cleared the mask; enable LINK before the
     * link comes back so the carrier transition raises it. */
    g_irq_seen = 0;
    if (!aplic_enable_machine_source(NIC_APLIC_SOURCE)) {
        check("reset: APLIC source setup", 0);
        return;
    }
    nic_write(NIC_IRQ_MASK, NIC_IRQ_LINK);
    enable_interrupts();
    if (!bringup(0)) {
        ok = 0;
    } else {
        if (!(g_irq_seen & NIC_IRQ_LINK)) {
            uart_printf("reset: no LINK interrupt on the carrier transition (seen %x)\n",
                        g_irq_seen);
            ok = 0;
        }
        send_tx(RESTART_LEN, station, 9u);
        if (!reap_rx(RESTART_LEN, station, 9u, "after reset"))
            ok = 0;
    }
    disable_interrupts();
    aplic_disable_machine_source(NIC_APLIC_SOURCE);
    nic_write(NIC_IRQ_MASK, 0);
    check("reset", ok);
}

int main(void)
{
    uart_printf("nic_loopback\n");
    select_loopback();
    if (!bringup(1)) {
        uart_printf("bringup FAIL\n<<FAIL>>\n");
        return 1;
    }
    uart_printf("bringup OK\n");
    test_frames();
    if (!NIC_CMO_LOOPBACK) {
        test_irq();
        test_filter();
        test_reset();
    }
    if (g_failures == 0) {
        uart_printf("<<PASS>>\n");
    } else {
        uart_printf("%u failures\n<<FAIL>>\n", g_failures);
    }
    return 0;
}
