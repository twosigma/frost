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

// a0 is the trip count, a1 points to aligned data and a2 to the result.
// a3/a4 hold the repeated 64-bit source patterns, a5 the mask. No vector
// state crosses the call boundary, including during a Linux syscall.
    .text

// Signed packed dot from Zvdot4a8i draft 0.7 (formerly `Zvqdotq`).
// vdot4a.vv shares the vqdot.vv encoding. The assembler's x fields encode
// vector numbers.
    .macro DOT vd, vs2
    .insn r 0x57, 2, 0x59, \vd, x16, \vs2
    .endm

    .macro PING
    DOT x24, x8
    DOT x28, x12
    .endm

    .macro STEP_LOAD
    vle32.v v24, (a1)
    add a1, a1, t4
    .endm

    .macro GCM
    vaesem.vv v24, v8
    vghsh.vv v28, v8, v16
    .endm

    .macro RELOAD
    vle32.v v12, (a1)
    DOT x24, x8
    DOT x24, x8
    DOT x24, x8
    DOT x24, x8
    DOT x24, x8
    DOT x24, x8
    vle32.v v8, (a1)
    DOT x28, x12
    DOT x28, x12
    DOT x28, x12
    DOT x28, x12
    DOT x28, x12
    DOT x28, x12
    .endm

    .macro KERNEL name, width, size, count, insn:vararg
    .balign 32
    .global \name
    .type \name, @function
\name:
    vsetvli t0, zero, e64, m8, tu, mu
    vmv.v.x v0, a5
    vmv.v.x v8, a3
    vmv.v.x v16, a4
    vmv.v.i v24, 0
    li t1, 8
    li t2, 64
    li t3, 1
    fmv.d.x ft0, a3
    .ifc \name,vle32_m8_stream_2m
    csrr t4, vlenb
    slli t4, t4, 3
    .endif
    vsetvli t0, zero, e\width, m\size, tu, mu
1:
    .rept \count
    \insn
    .endr
    addi a0, a0, -1
    bnez a0, 1b
    vs8r.v v24, (a2)
    vsetivli zero, 0, e8, m1, ta, ma
    vle8.v v0, (a1)
    fence rw, rw
    .rept 4
    nop
    .endr
    ret
    .size \name, .-\name
    .endm

#define CASE(name, tier, event, sew, m, repeat, b256, b512, d256, d512, inputs, answer, ...) \
    KERNEL name, sew, m, repeat, __VA_ARGS__
#include "matrix.def"

#ifdef MATRIX_SMODE
// Only the leaf kernel and its ECALL run as supervisor. All inputs are
// already in a0..a5. No stack or application code is needed on a fault.
    .balign 4
    .global run_supervisor
    .type run_supervisor, @function
run_supervisor:
    addi sp,sp,-32
    sd ra,0(sp)
    csrr t0,mtvec
    sd t0,8(sp)
    csrr t0,mstatus
    sd t0,16(sp)
    la t0,.Lexit
    csrw mtvec,t0
    li t0,0x1800
    csrc mstatus,t0
    li t0,0x800
    csrs mstatus,t0
    csrw mepc,a6
    la ra,.Ldone
    mret
.Ldone:
    ecall
    .balign 4
.Lexit:
    csrr a0,mcause
    ld t0,8(sp)
    csrw mtvec,t0
    ld t0,16(sp)
    csrw mstatus,t0
    ld ra,0(sp)
    addi sp,sp,32
    ret
    .size run_supervisor, .-run_supervisor
#endif
