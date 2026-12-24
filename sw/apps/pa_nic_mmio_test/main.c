/*
 *    Copyright (c) 2026 John Goodacre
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

/* CPU-visible wide NIC register publication through the full FROST top.
 * This checks the MMIO ABI transport, not a packet or a product DMC path. */
#include <stdint.h>

#include "nic.h"
#include "uart.h"

/* ABI_CTRL's wide-mode bits; bits 3 and 4 advertise checksum and segmentation offload. */
#define NIC_ABI_WIDE_MASK (NIC_ABI_WIDE | NIC_ABI_WIDE_SUPPORTED)

#ifndef FROST_DDR_CAPACITY_LOG2_BYTES
#error FROST_DDR_CAPACITY_LOG2_BYTES must match the RTL build
#endif
#if FROST_DDR_CAPACITY_LOG2_BYTES < 30 || FROST_DDR_CAPACITY_LOG2_BYTES > 37
#error DDR aperture must be one of 1..128 GiB
#endif

#define DDR_END (0x80000000ul + (1ul << FROST_DDR_CAPACITY_LOG2_BYTES))

static uint64_t base_readback(uint32_t offset)
{
    return (uint64_t) nic_read(offset) | ((uint64_t) nic_read(offset + 4u) << 32);
}

int main(void)
{
    const uint64_t rx = DDR_END - 0x3000ul;
    const uint64_t tx = DDR_END - 0x2000ul;
    int failures = 0;
    unsigned wait;

    for (wait = 0; wait < 100000u; ++wait) {
        uint32_t status = nic_read(NIC_STATUS);
        if (!(status & NIC_STATUS_RESET_BUSY) &&
            (status & (NIC_STATUS_RX_IDLE | NIC_STATUS_TX_IDLE)) ==
                (NIC_STATUS_RX_IDLE | NIC_STATUS_TX_IDLE))
            break;
    }
    if (wait == 100000u || (nic_read(NIC_ABI_CTRL) & NIC_ABI_WIDE_MASK) != NIC_ABI_WIDE_SUPPORTED) {
        uart_printf("PA NIC wide ABI unavailable\n");
        failures++;
    }
    nic_select_wide();
    if ((nic_read(NIC_ABI_CTRL) & NIC_ABI_WIDE_MASK) != (NIC_ABI_WIDE | NIC_ABI_WIDE_SUPPORTED)) {
        uart_printf("PA NIC wide ABI switch failed\n");
        failures++;
    }

    nic_write64(NIC_RX_BASE64, rx);
    nic_write64(NIC_TX_BASE64, tx);
    const uint64_t got_rx = base_readback(NIC_RX_BASE64);
    const uint64_t got_tx = base_readback(NIC_TX_BASE64);
    if (got_rx != rx || got_tx != tx) {
        uart_printf("PA NIC wide base readback failed: rx=%lx tx=%lx\n", got_rx, got_tx);
        failures++;
    }
    /* A legacy word write must not tear a live wide address. Neither
     * direction is enabled in this test. */
    nic_write(NIC_RX_BASE, 0x80001000u);
    if (base_readback(NIC_RX_BASE64) != rx || base_readback(NIC_TX_BASE64) != tx) {
        uart_printf("PA NIC wide base torn by legacy write\n");
        failures++;
    }

    if (FROST_DDR_CAPACITY_LOG2_BYTES >= 31 && FROST_DDR_CAPACITY_LOG2_BYTES <= 35) {
        const uint64_t low_rx = 0x80004000ul;
        /* The physical port spans one bit more than the capacity exponent
         * because DDR starts at 2 GiB, and two bits more at 2 GiB, where the
         * Svpbmt alias lies above DDR. A rejected write keeps both halves. */
        const unsigned port_bits =
            FROST_DDR_CAPACITY_LOG2_BYTES == 31 ? 33u : FROST_DDR_CAPACITY_LOG2_BYTES + 1u;
        const uint64_t outside_port = 1ul << port_bits;
        nic_write64(NIC_RX_BASE64, outside_port);
        nic_write64(NIC_TX_BASE64, outside_port);
        if (base_readback(NIC_RX_BASE64) != rx || base_readback(NIC_TX_BASE64) != tx) {
            uart_printf("PA NIC out-of-width base write was accepted\n");
            failures++;
        }

        /* The RX and TX bases now have distinct high words above 2 GiB. */
        nic_write64(NIC_RX_BASE64, low_rx);
        const uint64_t new_rx = base_readback(NIC_RX_BASE64);
        const uint64_t new_tx = base_readback(NIC_TX_BASE64);
        if (new_rx != low_rx || new_tx != tx) {
            uart_printf("PA NIC independent base readback failed: rx=%lx tx=%lx\n", new_rx, new_tx);
            failures++;
        }
        if (!failures)
            uart_printf("PA NIC end=%lx rejected=%lx rx=%lx tx=%lx updated rx=%lx\n",
                        DDR_END,
                        outside_port,
                        got_rx,
                        got_tx,
                        new_rx);
    }

    uart_printf(failures ? "<<FAIL>>\n" : "<<PASS>>\n");
    for (;;) {
    }
}
