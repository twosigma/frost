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

/* Common HTIF envelope. The row scratch is naturally aligned, even when the
 * next 12-byte row header leaves its payload only four-byte aligned. */
    .section .init,"ax"
    .option norelax
    .option norvc
    .option nopic
    .globl _start
_start:
    lla sp,stack_top
#ifdef SPIKE_RECOVERY
    li s10,0
#endif
    lla t0,reference_trap
    csrw mtvec,t0
    li t0,0x6600
    csrs mstatus,t0
    csrw fcsr,zero
    lla s0,begin_signature
    csrr t0,vlenb
    sd t0,0(s0)
    csrr t0,misa
    sd t0,8(s0)
    addi s0,s0,16

    .macro trial id, phase, length
    li t0,\id
    sw t0,0(s0)
    li t0,\phase
    sw t0,4(s0)
    li t0,\length
    sw t0,8(s0)
    addi s0,s0,12
    lla s1,row
    lla s2,guards
    addi s2,s2,64
    run_case \id,\phase
    lla t0,row
    li t1,\length
1:  lw t2,0(t0)
    sw t2,0(s0)
    addi t0,t0,4
    addi s0,s0,4
    addi t1,t1,-4
    bnez t1,1b
    .endm

#include "selection.inc"
    li t1,1
    j finish
    .balign 4
#ifndef SPIKE_RECOVERY
reference_trap:
#endif
failed:
    li t1,3
finish:
    lla t0,tohost
    fence
    sd t1,0(t0)
1:  j 1b
    .section .tohost,"aw"
    .balign 64
    .globl tohost,fromhost
tohost: .dword 0
    .balign 64
fromhost: .dword 0
    .section .signature,"aw"
    .balign 16
    .globl begin_signature,end_signature
begin_signature:
    .zero SIGNATURE_BYTES
    .balign 16
end_signature:
    .bss
    .balign 64
guards: .zero 256
row: .zero 5504
scratch: .zero 2048
