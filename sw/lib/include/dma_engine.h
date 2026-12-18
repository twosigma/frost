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
 * DMA test engine register interface (hw/rtl/cpu_and_mem/dma_test_engine.sv).
 *
 * The engine is a DMA master on the cache hierarchy's coherent DMA port,
 * driven from a 256-byte window of 32-bit registers at DMA_ENGINE_BASE.
 * Addresses must lie in cached DDR. START snapshots the registers so software
 * can program the next transfer while BUSY.
 *
 * Copy mode transfers LEN bytes from SRC to DST, which must have the same
 * offset within a 32-byte line. It walks both ranges in increasing address
 * order, completing each destination write before reading the next source
 * line. Overlapping ranges are accepted. If SRC < DST < SRC + LEN, an
 * earlier write can overwrite bytes before a later source read.
 *
 * Fill mode writes PATTERN + i to the i-th 32-bit word of [DST, DST+LEN)
 * (the word holding DST is word 0). The optional write of STATUS_VALUE to
 * STATUS_ADDR follows completion of all data writes. The completion
 * interrupt follows any status write. ABORT waits for any outstanding
 * response before completing with ERROR.
 *
 * CTRL bit 3 reports the engine's IRQ level on APLIC source 3. An accepted
 * START clears DONE and ERROR and retains the IRQ level. On completion,
 * including after ABORT or a response error, the level takes the MODE bit 2
 * value saved at START. A rejected idle START clears DONE, sets ERROR and
 * retains the IRQ level. To service each completion by interrupt, read its
 * status and write ACK while idle before the next START. ACK clears DONE,
 * ERROR and the IRQ level.
 *
 * MODE_BURST moves each line as four 8-byte AXI beats. Each beat issues a
 * coherent line request except a write beat with no byte strobes set.
 * The default uses one 32-byte beat per line. Without concurrent stores to
 * the source or destination, both beat modes produce the same data. Concurrent
 * stores can make a burst copy mix older and newer source data within a line.
 */
#ifndef DMA_ENGINE_H
#define DMA_ENGINE_H

#include <stdint.h>

#include "mmio.h"

#define DMA_ENGINE_CTRL 0x00u
#define DMA_ENGINE_ACK 0x04u
#define DMA_ENGINE_SRC 0x08u
#define DMA_ENGINE_DST 0x0Cu
#define DMA_ENGINE_LEN 0x10u
#define DMA_ENGINE_MODE 0x14u
#define DMA_ENGINE_PATTERN 0x18u
#define DMA_ENGINE_STATUS_ADDR 0x1Cu
#define DMA_ENGINE_STATUS_VALUE 0x20u
#define DMA_ENGINE_LINES 0x24u
#define DMA_ENGINE_ABI_CTRL 0x28u
#define DMA_ENGINE_SRC64 0x40u
#define DMA_ENGINE_DST64 0x48u
#define DMA_ENGINE_STATUS_ADDR64 0x50u
#define DMA_ENGINE_ABI_WIDE (1u << 0)
#define DMA_ENGINE_ABI_WIDE_SUPPORTED (1u << 1)

#define DMA_ENGINE_CTRL_START (1u << 0)
#define DMA_ENGINE_CTRL_ABORT (1u << 2)
#define DMA_ENGINE_STATUS_BUSY (1u << 0)
#define DMA_ENGINE_STATUS_DONE (1u << 1)
#define DMA_ENGINE_STATUS_ERROR (1u << 2)
#define DMA_ENGINE_STATUS_IRQ (1u << 3)

#define DMA_ENGINE_MODE_COPY 0u
#define DMA_ENGINE_MODE_FILL (1u << 0)
#define DMA_ENGINE_MODE_STATUS (1u << 1)
#define DMA_ENGINE_MODE_IRQ (1u << 2)
#define DMA_ENGINE_MODE_BURST (1u << 3)

#define DMA_ENGINE_APLIC_SOURCE 3u

static inline volatile mmio_u32_t *dma_engine_reg(uint32_t offset)
{
    return (volatile mmio_u32_t *) (DMA_ENGINE_BASE + offset);
}

/* Raw MMIO for ordering tests. Callers must order buffer accesses when
 * bypassing dma_engine_start() and dma_engine_wait(). */
static inline void dma_engine_write(uint32_t offset, uint32_t value)
{
    *dma_engine_reg(offset) = value;
}

static inline uint32_t dma_engine_read(uint32_t offset)
{
    return *dma_engine_reg(offset);
}

/** The extended bank requires one aligned RV64 store, never two word stores. */
static inline void dma_engine_write64(uint32_t offset, uint64_t value)
{
    *(volatile uint64_t *) (DMA_ENGINE_BASE + offset) = value;
}

/**
 * Select wide mode while idle. A mode change clears SRC, DST and STATUS_ADDR.
 * Writing the current mode preserves all three addresses.
 */
static inline void dma_engine_select_wide(void)
{
    dma_engine_write(DMA_ENGINE_ABI_CTRL, DMA_ENGINE_ABI_WIDE);
}

static inline void dma_engine_setup64(uint64_t src,
                                      uint64_t dst,
                                      uint32_t len,
                                      uint32_t mode,
                                      uint32_t pattern,
                                      uint64_t status_addr,
                                      uint32_t status_value)
{
    dma_engine_write64(DMA_ENGINE_SRC64, src);
    dma_engine_write64(DMA_ENGINE_DST64, dst);
    dma_engine_write(DMA_ENGINE_LEN, len);
    dma_engine_write(DMA_ENGINE_MODE, mode);
    dma_engine_write(DMA_ENGINE_PATTERN, pattern);
    dma_engine_write64(DMA_ENGINE_STATUS_ADDR64, status_addr);
    dma_engine_write(DMA_ENGINE_STATUS_VALUE, status_value);
}

/** Program a transfer without starting it. */
static inline void dma_engine_setup(uint32_t src,
                                    uint32_t dst,
                                    uint32_t len,
                                    uint32_t mode,
                                    uint32_t pattern,
                                    uint32_t status_addr,
                                    uint32_t status_value)
{
    dma_engine_write(DMA_ENGINE_SRC, src);
    dma_engine_write(DMA_ENGINE_DST, dst);
    dma_engine_write(DMA_ENGINE_LEN, len);
    dma_engine_write(DMA_ENGINE_MODE, mode);
    dma_engine_write(DMA_ENGINE_PATTERN, pattern);
    dma_engine_write(DMA_ENGINE_STATUS_ADDR, status_addr);
    dma_engine_write(DMA_ENGINE_STATUS_VALUE, status_value);
}

static inline void dma_engine_start(void)
{
    __asm__ volatile("fence w, o" ::: "memory");
    dma_engine_write(DMA_ENGINE_CTRL, DMA_ENGINE_CTRL_START);
}

static inline uint32_t dma_engine_status(void)
{
    return dma_engine_read(DMA_ENGINE_CTRL);
}

/** Spin until the engine is idle; returns the final status word. */
static inline uint32_t dma_engine_wait(void)
{
    uint32_t status;
    do {
        status = dma_engine_status();
    } while (status & DMA_ENGINE_STATUS_BUSY);
    __asm__ volatile("fence i, rw" ::: "memory");
    return status;
}

static inline void dma_engine_ack(void)
{
    dma_engine_write(DMA_ENGINE_ACK, 1u);
}

#endif /* DMA_ENGINE_H */
