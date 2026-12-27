//    Copyright 2026 Two Sigma Open Source, LLC
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.


// a0 and a1 are packed panels. Column j of the product lives in v16+j.
// .insn uses x registers for the vector and FP register numbers.
    .text
    .macro begin name, type=0x13
    .balign 32
    .global \name
    .type \name, @function
\name:
    li t0, \type
    vsetvl t1, zero, t0
    vmv.v.i v16, 0
    .endm

    .macro finish name
    vs8r.v v16, (a2)
    ret
    .size \name, .-\name
    .endm

    .macro matrix name, chunks, op, f3=0, type=0x13
    begin \name, \type
    .rept \chunks
    vle32.v v0, (a0)
    vle32.v v8, (a1)
    addi a0, a0, 256
    addi a1, a1, 256
    .insn r 0x57, \f3, \op, x16, x0, x8
    .endr
    finish \name
    .endm

    matrix mm4, 2, 0x77
    matrix mm8, 4, 0x75
    matrix mmbf, 8, 0x2b, 1, 0x0600000000000013

    begin dot_vx
    vsetvli t0, zero, e32, m1, ta, ma
    li a3, 8
1:
    .irp v, 0, 1, 2, 3
    vle32.v v\v, (a0)
    addi a0, a0, 32
    lw t0, 0(a1)
    lw t1, 4(a1)
    lw t2, 8(a1)
    lw t3, 12(a1)
    lw t4, 16(a1)
    lw t5, 20(a1)
    lw t6, 24(a1)
    lw a4, 28(a1)
    addi a1, a1, 32
    .insn r 0x57, 6, 0x59, x16, t0, x\v
    .insn r 0x57, 6, 0x59, x17, t1, x\v
    .insn r 0x57, 6, 0x59, x18, t2, x\v
    .insn r 0x57, 6, 0x59, x19, t3, x\v
    .insn r 0x57, 6, 0x59, x20, t4, x\v
    .insn r 0x57, 6, 0x59, x21, t5, x\v
    .insn r 0x57, 6, 0x59, x22, t6, x\v
    .insn r 0x57, 6, 0x59, x23, a4, x\v
    .endr
    addi a3, a3, -1
    bnez a3, 1b
    finish dot_vx

    begin bf_vf
    vsetvli t0, zero, e16, mf2, ta, ma
    li a3, 32
1:
    .irp v, 0, 1, 2, 3
    vle16.v v\v, (a0)
    addi a0, a0, 16
    flh ft0, 0(a1)
    flh ft1, 2(a1)
    flh ft2, 4(a1)
    flh ft3, 6(a1)
    flh ft4, 8(a1)
    flh ft5, 10(a1)
    flh ft6, 12(a1)
    flh ft7, 14(a1)
    addi a1, a1, 16
    .insn r 0x57, 5, 0x77, x16, x0, x\v
    .insn r 0x57, 5, 0x77, x17, x1, x\v
    .insn r 0x57, 5, 0x77, x18, x2, x\v
    .insn r 0x57, 5, 0x77, x19, x3, x\v
    .insn r 0x57, 5, 0x77, x20, x4, x\v
    .insn r 0x57, 5, 0x77, x21, x5, x\v
    .insn r 0x57, 5, 0x77, x22, x6, x\v
    .insn r 0x57, 5, 0x77, x23, x7, x\v
    .endr
    addi a3, a3, -1
    bnez a3, 1b
    finish bf_vf

    begin dot_vv
    li a3, 8
1:
    .rept 4
    vle32.v v0, (a0)
    vle32.v v8, (a1)
    addi a0, a0, 256
    addi a1, a1, 256
    .insn r 0x57, 2, 0x59, x16, x0, x8
    .endr
    addi a3, a3, -1
    bnez a3, 1b
    finish dot_vv

    begin bf_vv
    vsetvli t0, zero, e16, m4, ta, ma
    li a3, 32
1:
    .rept 4
    vle16.v v0, (a0)
    vle16.v v8, (a1)
    addi a0, a0, 128
    addi a1, a1, 128
    .insn r 0x57, 1, 0x77, x16, x0, x8
    .endr
    addi a3, a3, -1
    bnez a3, 1b
    finish bf_vv
