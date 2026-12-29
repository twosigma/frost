// Copyright 2026 Two Sigma Open Source, LLC
// SPDX-License-Identifier: Apache-2.0

#ifndef PROBE_VLEN
#define PROBE_VLEN 256
#endif

#ifndef PROBE_LMUL
#define PROBE_LMUL 8
#endif

#if PROBE_LMUL == 1
#define VLMUL m1
#elif PROBE_LMUL == 2
#define VLMUL m2
#elif PROBE_LMUL == 4
#define VLMUL m4
#elif PROBE_LMUL == 8
#define VLMUL m8
#else
#error "unsupported PROBE_LMUL"
#endif

#define GROUP_BYTES ((PROBE_VLEN / 8) * PROBE_LMUL)

    .text

    .macro begin_window
    fence rw,rw
    csrr t6, mcycle
    .endm

    .macro end_window
    fence rw,rw
    csrr t5, mcycle
    sub a1, t5, t6
    ret
    .endm

    // Each iteration reads four groups. The final scalar moves
    // and fence make the measured window include the completed loads.
    .balign 16
    .globl scan
    .type scan,@function
scan:
    vsetvli t0,zero,e64,VLMUL,ta,ma
    begin_window
1:  vle64.v v0,(a0)
    addi a0,a0,GROUP_BYTES
    vle64.v v8,(a0)
    addi a0,a0,GROUP_BYTES
    vle64.v v16,(a0)
    addi a0,a0,GROUP_BYTES
    vle64.v v24,(a0)
    addi a0,a0,GROUP_BYTES
    addi a1,a1,-1
    bnez a1,1b
    vmv.x.s a0,v0
    vmv.x.s t1,v8
    vmv.x.s t2,v16
    vmv.x.s t3,v24
    add a0,a0,t1
    add a0,a0,t2
    add a0,a0,t3
    end_window
    .size scan,.-scan

    .balign 16
    .globl chase
    .type chase,@function
chase:
    begin_window
1:  .rept 16
    ld a0,0(a0)
    .endr
    addi a1,a1,-1
    bnez a1,1b
    end_window
    .size chase,.-chase

    // Dependent copy: each store reads the register group just loaded.
    .balign 16
    .globl copy_dep_loop
    .type copy_dep_loop,@function
copy_dep_loop:
    vsetvli t0,zero,e64,VLMUL,ta,ma
    begin_window
1:  vle64.v v0,(a0)
    addi a0,a0,GROUP_BYTES
    vse64.v v0,(a1)
    addi a1,a1,GROUP_BYTES
    vle64.v v8,(a0)
    addi a0,a0,GROUP_BYTES
    vse64.v v8,(a1)
    addi a1,a1,GROUP_BYTES
    addi a2,a2,-1
    bnez a2,1b
    vmv.x.s a0,v8
    end_window
    .size copy_dep_loop,.-copy_dep_loop

    // Independent copy: store uses a separate register group from the loads.
    .balign 16
    .globl copy_indep_loop
    .type copy_indep_loop,@function
copy_indep_loop:
    vsetvli t0,zero,e64,VLMUL,ta,ma
    vmv.v.i v16,9
    begin_window
1:  vle64.v v0,(a0)
    addi a0,a0,GROUP_BYTES
    vse64.v v16,(a1)
    addi a1,a1,GROUP_BYTES
    vle64.v v8,(a0)
    addi a0,a0,GROUP_BYTES
    vse64.v v16,(a1)
    addi a1,a1,GROUP_BYTES
    addi a2,a2,-1
    bnez a2,1b
    vmv.x.s a0,v8
    end_window
    .size copy_indep_loop,.-copy_indep_loop

    // Mixed traffic uses two loads per independent store.
    .balign 16
    .globl mixed_loop
    .type mixed_loop,@function
mixed_loop:
    vsetvli t0,zero,e64,VLMUL,ta,ma
    vmv.v.i v16,7
    begin_window
1:  vle64.v v0,(a0)
    addi a0,a0,GROUP_BYTES
    vle64.v v8,(a0)
    addi a0,a0,GROUP_BYTES
    vse64.v v16,(a1)
    addi a1,a1,GROUP_BYTES
    addi a2,a2,-1
    bnez a2,1b
    vmv.x.s a0,v0
    vmv.x.s t1,v8
    add a0,a0,t1
    end_window
    .size mixed_loop,.-mixed_loop
