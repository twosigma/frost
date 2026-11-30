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

/*
 * Timing loops for ldlat_probe. sscratch carries the trace id of each timed
 * window (zero outside), so a simulation watcher can follow it.
 */
    .option norvc
    .text
    .global ld_chain
/* a0 = start, a1 = warm loads, a2 = timed groups of eight, a3 = trace id,
 * a4 = 1 to translate through MPRV with MPP=S. Returns cycles in a0 and the
 * final pointer in a1. */
ld_chain:
    li t0, 0x21800
    csrc mstatus, t0
    beqz a4, 1f
    li t0, 0x20800
    csrs mstatus, t0
1:  ld a0, 0(a0)
    addi a1, a1, -1
    bnez a1, 1b
    csrw sscratch, a3
    rdcycle t1
2:  .rept 8
    ld a0, 0(a0)
    .endr
    addi a2, a2, -1
    bnez a2, 2b
    rdcycle t2
    csrw sscratch, zero
    li t0, 0x20000
    csrc mstatus, t0
    mv a1, a0
    sub a0, t2, t1
    ret

    .global add_chain
/* a0 = groups of 32 dependent adds, a1 = trace id. Returns cycles. */
add_chain:
    li t3, 1
    li t4, 0
    csrw sscratch, a1
    rdcycle t1
1:  .rept 32
    add t4, t4, t3
    .endr
    addi a0, a0, -1
    bnez a0, 1b
    rdcycle t2
    csrw sscratch, zero
    sub a0, t2, t1
    ret
