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

/* Firmware entry probe. Compare bytes fetched as data after the FSBL's FENCE.I. */
.section .text
.globl _start
_start:
    auipc t0, 0
    lwu t1, 0(t0)
    li t2, 0x297                  /* auipc t0, 0 */
    bne t1, t2, fail
    bnez a0, fail
    lw t1, 0(a1)
    li t2, 0xffffffffedfe0dd0    /* d0 0d fe ed */
    bne t1, t2, fail
    lwu t1, 4(a1)
    rev8 t1, t1
    srli t1, t1, 32
    li t2, DTB_SIZE
    bne t1, t2, fail

    mv a0, a1
    li a2, DTB_HASH
    jal check_bytes
    li a0, 0x80200000
    li t1, UBOOT_SIZE
    li a2, UBOOT_HASH
    jal check_bytes

    li t0, 0x40000000
    li t1, 'P'
    sb t1, 0(t0)
    li t1, 'A'
    sb t1, 0(t0)
    li t1, 'S'
    sb t1, 0(t0)
    sb t1, 0(t0)
    li t1, 10
    sb t1, 0(t0)
    li t0, 0x80200000
    jr t0

/* FNV-1a over the complete FDT and payload, using independent fixture hashes. */
check_bytes:
    li t2, 2166136261
    li t3, 16777619
1:  lbu t4, 0(a0)
    xor t2, t2, t4
    mulw t2, t2, t3
    addi a0, a0, 1
    addi t1, t1, -1
    bnez t1, 1b
    sext.w a2, a2
    bne t2, a2, fail
    ret
fail:
    li t0, 0x40000000
    li t1, 'F'
    sb t1, 0(t0)
    li t1, 'A'
    sb t1, 0(t0)
    li t1, 'I'
    sb t1, 0(t0)
    li t1, 'L'
    sb t1, 0(t0)
    li t1, 10
    sb t1, 0(t0)
1:  j 1b
