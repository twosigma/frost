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

    .text
    .option push
    .option norelax
    .option norvc
    .globl initial_s, dispatch_s, vtab
    /* Never entered: the harness selects this label only for a resumable user program. */
initial_s:
    j initial_s

    /* Every supervisor entry runs the C handler, which returns nonzero to resume the program at
     * its saved sepc and zero to hand control back to the machine-mode driver. */
dispatch_s:
    rdtime a0
    li sp,0x3c000
    lla gp,__global_pointer$
    call on_s
    beqz a0,return_m
    lla sp,s_frame
    ld t0,264(sp)
    csrw sepc,t0
    ld t0,280(sp)
    csrw sstatus,t0
    csrw sscratch,sp
    .irp n,1,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    ld x\n,8*\n(sp)
    .endr
    ld sp,16(sp)
    sret

    /* Vectored supervisor table: exceptions enter at slot 0 and interrupt k at slot k. */
    .balign 64
vtab:
    .rept 16
    j s_vector
    .endr
    .option pop
