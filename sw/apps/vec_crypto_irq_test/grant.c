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
 * The bench asserts MTIP at each slot 6 or execution milestone. The handler
 * records the trap PC and vector CSRs, then reads the destination before
 * saving the active group. The watcher checks the scalar commits and both
 * stores against independent SHA-512 and GHASH models.
 */
#include "../vec_common/vec_test.h"
#include "mmio.h"

extern void grant_trials(void);
#define STR_(x) #x
#define STR(x) STR_(x)
#if CRYPTO_IRQ_GRANT == 0x2c
#define SEW "32"
#else
#define SEW "64"
#endif

__asm__(
    ".pushsection .text.grant_trials,\"ax\"\n"
    ".option push\n"
    ".option arch, +v\n"
    ".option norvc\n"
    ".balign 4\n"
    "grant_handler:\n"
    "csrr a2,mepc\n"
    "csrr a3,vl\n"
    "csrr a4,vtype\n"
    "csrr a5,vstart\n"
    /* Copy the late CSR results through the ordinary scalar commit ports. */
    "mv a2,a2\n"
    "mv a3,a3\n"
    "mv a4,a4\n"
    "mv a5,a5\n"
    "vmv.x.s a6,v16\n"
    "vmv.x.s a7,v17\n" /* high half of SHA-512 at VLEN 128 */
    /* Retire the full CSR above. Route the store on SEW and LMUL. */
    "andi t4,a4,255\n"
    "beq t4,t5,1f\n"
    "vse64.v v16,(a1)\n"
    "mret\n"
    "1: vse32.v v16,(a1)\n"
    "mret\n"
    "grant_trials:\n"
    "la a2,grant_handler\n"
    "csrw mtvec,a2\n"
    "li a0,0x81000000\n"
    "addi a1,a0,64\n"
    "li a2,128\n"
    "csrs mie,a2\n"
    "csrsi mstatus,8\n"
    "vsetivli zero,4,e" SEW ",m2,tu,mu\n"
    "vmv.v.i v8,3\n"
    "vid.v v24\n"
    "li t5,17\n"
    "li t0,19\n" /* Three timing probes, then two eight-event sweeps. */
    ".balign 64\n"
    "1: li t4,0\n"
    "vmv.v.i v16,5\n"
    "csrr t2,vl\n"
    ".rept 8\naddi t2,zero,2\n.endr\n"
    /* Hold the head until both younger integer pipes can contest slot 6. */
    ".rept 2\naddi t2,t2,1\n.endr\n"
    "grant_op: .word (" STR(
        CRYPTO_IRQ_GRANT) " << 26) | 0x028c2877\n" /* vd=v16, vs2=v8, vs1=v24 */
                          "vmv.x.s t1,v16\n"
                          "vse" SEW ".v v16,(a0)\n"
                          /* Keep both integer pipes supplied and advance past the 32-entry ROB. */
                          ".rept 20\naddi t2,zero,2\naddi t3,zero,3\n.endr\n"
                          "2: beqz t4,2b\n"
                          "addi t0,t0,-1\n"
                          "bnez t0,1b\n"
                          "csrci mstatus,8\n"
                          "ret\n"
                          ".option pop\n"
                          ".popsection\n");

int main(void)
{
    vt_enable_vector();
    MTIMECMP_HI = ~0u;
    grant_trials();
    vt_puts("<<PASS>>\r\n");
    return 0;
}
