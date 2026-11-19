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

#ifndef MMIO_H
#define MMIO_H

/**
 * Memory-mapped I/O addresses for the on-chip peripherals.
 *
 * The addresses are PROVIDE symbols in the linker scripts (common/link.ld and
 * the others under sw/) and must match the decode in soc_top.sv.
 *
 * Usage:
 *   #include "mmio.h"
 *   UART_TX = 'A';              // Write to UART
 *   uint32_t t = MTIME_LO;      // Read timer
 */

#include "pointer.h"
#include <stdint.h>

/* ========================================================================== */
/* Linker-provided symbols                                                    */
/* ========================================================================== */

/* Keep linker symbols volatile and non-const: GCC can treat loads through
 * these casts as loads of the declared object and hoist a nonvolatile poll. */
extern volatile unsigned long UART_ADDR;
extern volatile uint8_t UART_RX_DATA_ADDR;
extern volatile uint32_t UART_RX_STATUS_ADDR;
extern volatile unsigned long UART_TX_STATUS_ADDR;
extern volatile unsigned long FIFO0_ADDR;
extern volatile uint32_t FIFO1_ADDR;
extern volatile uint32_t MTIME_LO_ADDR;
extern volatile uint32_t MTIME_HI_ADDR;
extern volatile uint32_t MTIMECMP_LO_ADDR;
extern volatile uint32_t MTIMECMP_HI_ADDR;
extern volatile uint32_t MSIP_ADDR;

/* may_alias permits 32-bit accesses to the unsigned long linker symbols,
 * including in apps that override common.mk with strict aliasing enabled.
 * uint8_t needs no marker: a character type may alias anything.
 */
typedef uint32_t __attribute__((may_alias)) mmio_u32_t;

/* A register, or the base of a register window of len bytes, named by one of
 * the linker symbols (pointer.h makes the pointer). */
#define FROST_MMIO_REG(type, sym)                                                                  \
    (*(volatile type *) frost_mmio(FROST_SYMBOL_ADDRESS(sym), sizeof(type)))
#define FROST_MMIO_BASE(sym, len) ((uintptr_t) frost_mmio(FROST_SYMBOL_ADDRESS(sym), (len)))

/* ========================================================================== */
/* UART (0x40000000)                                                          */
/* ========================================================================== */

#define UART_TX FROST_MMIO_REG(uint8_t, UART_ADDR)
#define UART_RX_DATA FROST_MMIO_REG(uint8_t, UART_RX_DATA_ADDR)
#define UART_RX_STATUS FROST_MMIO_REG(mmio_u32_t, UART_RX_STATUS_ADDR)
#define UART_TX_STATUS FROST_MMIO_REG(mmio_u32_t, UART_TX_STATUS_ADDR)

/* ========================================================================== */
/* FIFOs (0x40000008, 0x4000000C)                                             */
/* ========================================================================== */

#define FIFO0 FROST_MMIO_REG(mmio_u32_t, FIFO0_ADDR)
#define FIFO1 FROST_MMIO_REG(mmio_u32_t, FIFO1_ADDR)

/* ========================================================================== */
/* Machine timer and software interrupt (0x40000010-0x40000020)               */
/* ========================================================================== */

#define MTIME_LO FROST_MMIO_REG(uint32_t, MTIME_LO_ADDR)
#define MTIME_HI FROST_MMIO_REG(uint32_t, MTIME_HI_ADDR)
#define MTIMECMP_LO FROST_MMIO_REG(uint32_t, MTIMECMP_LO_ADDR)
#define MTIMECMP_HI FROST_MMIO_REG(uint32_t, MTIMECMP_HI_ADDR)
#define MSIP FROST_MMIO_REG(uint32_t, MSIP_ADDR)

/* ========================================================================== */
/* DMA test engine (0x40020000; register map in dma_engine.h)                 */
/* ========================================================================== */

extern volatile unsigned long DMA_ENGINE_ADDR;
#define DMA_ENGINE_BASE FROST_MMIO_BASE(DMA_ENGINE_ADDR, 0x1000)

/* ========================================================================== */
/* Memory error unit (0x40021000; register map in memory_error.h)             */
/* ========================================================================== */

extern volatile unsigned long MEMORY_ERROR_ADDR;
#define MEMORY_ERROR_BASE FROST_MMIO_BASE(MEMORY_ERROR_ADDR, 0x1000)

/* ========================================================================== */
/* NIC (0x40030000; register map in nic.h)                                    */
/* ========================================================================== */

extern volatile unsigned long NIC_ADDR;
#define NIC_BASE FROST_MMIO_BASE(NIC_ADDR, 0x1000)

#endif /* MMIO_H */
