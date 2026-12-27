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

/* One loop iteration runs start_code, a run of adds that ends in a branch near
 * the end of the tail page, the last word of that page, and the head page.
 *   t3  1, but only after the divides
 *   t5  adds executed on the tail page before its last word
 *   t6  times the last word executed
 *   a3  adds executed on the head page
 * C enters each run of adds at a chosen distance from its branch. */

    .option push
    .option norvc
    .option norelax

    .text
    .balign 4
    .global start_code, start_code_end
start_code:
    addi t3, t2, 0
    .rept 12
    div  t3, t3, t4
    .endr
    div  t3, t3, t2
    jalr x0, 0(a0)
start_code_end:

    /* The adds wait for the divides, so they fill the reservation station and
     * then the fetch queue. The branch is always taken and predicted once
     * trained. It is the odd word of its fetch window. */
    .macro add_run target
    .rept 39
    add  t5, t5, t3
    .endr
    beq  x0, x0, \target
    .endm

    .section .bram_tail, "ax", @progbits
    .global tail_code, last_word_run_end, early_word_run_end
tail_code:                     /* page offset 0xc00 */
    add_run last_word
last_word_run_end:
    add_run early_word
early_word_run_end:
    .org tail_code + 0x3f4
early_word:                    /* page offset 0xff4 */
    add  t5, t5, t3
    add  t5, t5, t3
last_word:                     /* page offset 0xffc: word 1 is on the head page */
    add  t6, t6, t3

    .section .bram_head, "ax", @progbits
    .global head_code, head_code_end
head_code:                     /* page offset 0x000 */
    .rept 8
    add  a3, a3, t3
    .endr
    addi a1, a1, -1
    beq  a1, x0, 1f
    jalr x0, 0(a2)
1:  ecall                      /* page offset 0x02c */
head_code_end:

    .option pop
