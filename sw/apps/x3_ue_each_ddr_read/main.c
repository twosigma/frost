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

#include <stdint.h>

#include "memory_error.h"
#include "memory_error_load_trap.h"
#include "trap.h"
#include "uart.h"

#define LINE_A 0x81000000ul
#define LINE_B 0x81010000ul
#define LINE_C 0x81020000ul
#define CONTROL_WORD 0xa55aa55aa55aa55aul
#define AXI_SLVERR 2u
/* x3_ecc_reader waits up to 262,144 CPU clocks between polls. */
#define UE_POLL_BUDGET (3ul * 262144 + 4096)

#define DEMAND_LD(label, value, addr)                                                              \
    __asm__ volatile(".option push\n.option norvc\n.globl " #label "\n" #label ":\n"               \
                     "ld %0, 0(%1)\n.option pop"                                                   \
                     : "=r"(value)                                                                 \
                     : "r"(addr)                                                                   \
                     : "memory")

extern const char x3_ue_load_a[], x3_ue_load_b[];

typedef struct {
    memory_error_load_trap_t trap;
    uint32_t errors;
    uint32_t record;
} demand_fault_t;

static volatile uint32_t expected_fault;
static volatile uint32_t fault_count;
static volatile memory_error_load_trap_t last_fault;

static __attribute__((noreturn)) void fail(const char *message)
{
    uart_printf("%s\n<<FAIL>>\n", message);
    for (;;)
        wfi();
}

static __attribute__((interrupt("machine"), aligned(4))) void load_trap(void)
{
    unsigned long cause = csr_read(mcause);
    if (memory_error_skip_faulting_ld(cause, &expected_fault, &fault_count, &last_fault))
        return;

    uart_printf("Unexpected trap mcause=%lu mepc=0x%lx mtval=0x%lx\n",
                cause,
                csr_read(mepc),
                csr_read(mtval));
    fail("Unexpected trap in DDR check");
}

static uintptr_t wait_for_request(char phase, uintptr_t address)
{
    uart_printf("READY %c\n", phase);
    uintptr_t received;
    uintptr_t dependency;
    do {
        received = (uint8_t) uart_getchar();
        /* Form the address dependency before comparing with the phase constant. */
        __asm__ volatile("and %0, %1, zero" : "=r"(dependency) : "r"(received));
    } while (received != (uint8_t) phase);

    return address + dependency;
}

static void print_fault(char phase, const demand_fault_t *fault)
{
    uart_printf("%c mcause=%lu mepc=0x%lx mtval=0x%lx AXI_RD_ERRS=%u ID=%u RRESP=%u\n",
                phase,
                fault->trap.cause,
                fault->trap.pc,
                fault->trap.address,
                fault->errors,
                MEMORY_ERROR_AXI_ERR_ID(fault->record),
                MEMORY_ERROR_AXI_ERR_RESP(fault->record));
}

static demand_fault_t check_fault(char phase, uintptr_t pc, uintptr_t address, uint32_t count)
{
    demand_fault_t fault = {
        .trap = last_fault,
        .errors = memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS),
        .record = memory_error_read32(MEMORY_ERROR_AXI_ERR),
    };
    if (fault_count != count || fault.trap.cause != MEMORY_ERROR_LOAD_ACCESS_FAULT ||
        fault.trap.pc != pc || fault.trap.address != address || fault.errors != count ||
        MEMORY_ERROR_AXI_ERR_WRITE(fault.record) ||
        MEMORY_ERROR_AXI_ERR_RESP(fault.record) != AXI_SLVERR) {
        print_fault(phase, &fault);
        fail("DDR demand fault check failed");
    }
    return fault;
}

static uint32_t wait_for_ue_report(void)
{
    unsigned long start = csr_read(mcycle);
    uint32_t reports;
    do {
        reports = memory_error_read32(MEMORY_ERROR_UE_COUNT);
    } while (reports == 0 && csr_read(mcycle) - start < UE_POLL_BUDGET);
    return reports;
}

int main(void)
{
    disable_interrupts();
    memory_error_write32(MEMORY_ERROR_IRQ_EN, 0);
    set_trap_handler(load_trap);

    uintptr_t address = wait_for_request('a', LINE_A);
    if (!(memory_error_read32(MEMORY_ERROR_CAPS) & MEMORY_ERROR_CAPS_ECC) ||
        !memory_error_read32(MEMORY_ERROR_ECC_POLLS) ||
        memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS) ||
        memory_error_read32(MEMORY_ERROR_AXI_WR_ERRS))
        fail("Expected an active ECC reader, a completed poll and clean AXI counters");

    unsigned long value;
    expected_fault = 1;
    DEMAND_LD(x3_ue_load_a, value, address);
    demand_fault_t fault_a = check_fault('A', (uintptr_t) x3_ue_load_a, LINE_A, 1);

    address = wait_for_request('b', LINE_B);
    expected_fault = 1;
    DEMAND_LD(x3_ue_load_b, value, address);
    demand_fault_t fault_b = check_fault('B', (uintptr_t) x3_ue_load_b, LINE_B, 2);

    address = wait_for_request('c', LINE_C);
    uint32_t ue_reports = wait_for_ue_report();
    unsigned long ue_address = memory_error_read64(MEMORY_ERROR_UE_ADDR);
    DEMAND_LD(x3_ue_load_c, value, address);
    uint32_t errors = memory_error_read32(MEMORY_ERROR_AXI_RD_ERRS);
    bool control_ok = value == CONTROL_WORD && errors == 2 && fault_count == 2 &&
                      memory_error_read32(MEMORY_ERROR_AXI_ERR) == fault_b.record &&
                      memory_error_read32(MEMORY_ERROR_AXI_WR_ERRS) == 0;

    /* Keep the result output outside the interval used to capture the three reads. */
    print_fault('A', &fault_a);
    print_fault('B', &fault_b);
    uart_printf("UE reports=%u first=0x%lx\n", ue_reports, ue_address);
    uart_printf("C data=0x%lx AXI_RD_ERRS=%u\n", value, errors);
    if (!control_ok)
        fail("DDR corrected-data check failed");

    uart_puts("<<PASS>>\n");
    for (;;)
        wfi();
}
