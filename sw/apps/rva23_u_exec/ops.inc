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

/* Leaf ABI: a0 points to raw results, a1 to the middle of three cached
 * blocks. a2 and a3 carry the operands that vary between calls. Keep the
 * forced sites public so every ELF consumer can check their exact bytes. */
    .option push
    .option norelax
    .option arch, +v,+zba,+zbb,+zbs,+zfa,+zfhmin,+zvfhmin,+zvbb,+zicond,+zcb,+zicbom,+zicboz,+zicbop,+zawrs,+zimop,+zifencei
    .option norvc
    .pushsection .data.rel.ro, "aw"
    .globl probes
probes:
    .popsection

    .macro begin id
    .pushsection .data.rel.ro, "aw"
    .dword op_\id
    .popsection
    .globl op_\id
    .type op_\id, @function
op_\id:
    .endm

    .macro site id
    .globl site_\id
site_\id:
    .endm

    .macro finish id
    ret
    .globl end_\id
end_\id:
    .size op_\id, .-op_\id
    .endm

    begin 0
    li t0, 0x7fffffff
    li t1, 1
    site 0
    addw t2, t0, t1
    bgez t2, 1f
    sd t2, 0(a1)
    ld t2, 0(a1)
1:  sd t2, 0(a0)
    finish 0

    begin 1
    li t0, -1
    li t1, 1 << 63
    site 1
    mulhu t2, t0, t0
    div t3, t1, t0
    rem t4, t1, zero
    sd t2, 0(a0)
    sd t3, 8(a0)
    sd t4, 16(a0)
    finish 1

    /* Keep the constrained LR-to-SC window free of other memory traffic. */
    .macro increment id, width, base, offset
    li t0, 64
1:  site \id
    lr.\width t1, (\base)
    addi t1, t1, 1
    sc.\width t2, t1, (\base)
    beqz t2, 2f
    addi t0, t0, -1
    bnez t0, 1b
2:  sd t2, \offset(a0)
    .endm

    begin 2
    li t0, 6
    sd t0, 0(a1)
    increment 2, d, a1, 0
    li t0, 5
    amoadd.w t1, t0, (a1)
    sd t1, 8(a0)
    lw t2, 0(a1)
    sd t2, 16(a0)
    finish 2

    begin 3
    li t0, 0x3f800000
    li t1, 0x3f000000
    fmv.w.x ft0, t0
    fmv.w.x ft1, t1
    fsflags zero
    site 3
    fadd.s ft2, ft0, ft1, rne
    fsd ft2, 0(a0)
    frflags t0
    sd t0, 8(a0)
    finish 3

    begin 4
    li t0, 0x3ff8000000000000
    li t1, 0x4000000000000000
    fmv.d.x ft0, t0
    fmv.d.x ft1, t1
    fsflags zero
    site 4
    fmul.d ft2, ft0, ft1, rne
    fsd ft2, 0(a0)
    frflags t0
    sd t0, 8(a0)
    finish 4

    begin 5
    li t0, 7
    site 5
    .2byte 0x0285                /* c.addi t0,1 */
    site consumer
    addi t1, t0, 0
    sd t1, 0(a0)
    finish 5

    begin 6
    li t0, 3
    li t1, 5
    li t2, 1
    site 6
    sh1add t3, t0, t1
    clz t4, t2
    bset t5, zero, t4
    sd t3, 0(a0)
    sd t4, 8(a0)
    sd t5, 16(a0)
    finish 6

    begin 7
    frflags t6
    fsflags zero
    li t0, 3
    site 7
    csrrw t1, fflags, t0
    csrrsi t2, fflags, 4
    csrrci t3, fflags, 2
    csrr t4, fflags
    csrrw zero, fflags, t6
    frflags t5
    sd t1, 0(a0)
    sd t2, 8(a0)
    sd t3, 16(a0)
    sd t4, 24(a0)
    sd t5, 32(a0)
    finish 7

    begin 8
    fence
    site 8
    rdcycle t0
    rdtime t1
    rdinstret t2
    fence
    sd t0, 0(a0)
    sd t1, 8(a0)
    sd t2, 16(a0)
    finish 8

    begin 9
    li t0, 3
    site 9
    csrr t1, 0xc03
1:  addi t0, t0, -1
    site loop
    bnez t0, 1b
    csrr t2, 0xc03
    sd t1, 0(a0)
    sd t2, 8(a0)
    finish 9

    /* a1 and a2 are the executable and writable views of one page. */
    .macro publish insn
    li t0, \insn
    sw t0, 0(a2)
    fence rw,rw
#ifdef RVA23_LINUX
    mv a0, a1
    addi a1, a1, 8
    mv t3, a2
    li a2, 0
    li a7, 259                  /* riscv_flush_icache */
    ecall
    bnez a0, 2f
    addi a1, a1, -8
    mv a2, t3
#else
    fence.i
#endif
    jalr ra, 0(a1)
    .endm

    begin 10
    mv t6, ra
    mv t5, a0
    li t0, 0x00008067
    site 10
    sw t0, 4(a2)
    publish 0x00100513
    sd a0, 0(t5)
    publish 0x00200513
    sd a0, 8(t5)
2:  mv ra, t6
    finish 10

    begin 11
    sd zero, 0(a1)
    sd zero, 8(a1)
    addi t3, a1, 8
    increment 11, w, a1, 0
    increment 11d, d, t3, 8
    finish 11

    begin 12
    li t0, -2
    sw t0, 0(a1)
    li t0, 1 << 63
    sd t0, 8(a1)
    li t0, 1
    addi t1, a1, 8
    site 12
    amomin.w t2, t0, (a1)
    amomaxu.d t3, t0, (t1)
    sd t2, 0(a0)
    sd t3, 8(a0)
    finish 12

    begin 13
    site 13
    ld t0, 61(a1)
    site after_ld
    sd t0, 0(a0)
    li t1, 0x0123456789abcdef
    site split_sd
    sd t1, 61(a1)
    site after_sd
    addi t2, a1, 63
    vsetivli zero, 1, e32, m1, tu, mu
    site split_vector
    vle32.v v8, (t2)
    vmv.x.s t3, v8
    sd t3, 8(a0)
    finish 13

    begin 14
    addi t3, a1, 32
    increment 14, d, a1, 0
    increment 14d, d, t3, 8
    finish 14

    begin 15
    li t0, 37
    fsflags t0
    site 15
    .4byte 0x0100000f
    frflags t1
    sd t0, 0(a0)
    sd t1, 8(a0)
    fsflags zero
    finish 15

    begin 16
    addi t0, a1, 63
    site 16
    cbo.zero (t0)
    fence
    finish 16

    begin 17
    site 17
    cbo.clean (a1)
    fence
    site flush
    cbo.flush (a1)
    fence
    ld t0, 0(a1)
    sd t0, 0(a0)
    site inval
    cbo.inval (a1)
    fence
    finish 17

    begin 18
    site 18
    prefetch.i 0(a1)
    prefetch.r 32(a1)
    prefetch.w 64(a1)
    prefetch.i 0(a2)
    prefetch.r 0(a2)
    prefetch.w 0(a2)
    finish 18

    begin 19
    add t0, a1, a2
    site 19
    cbo.zero (t0)
    fence
    finish 19

    begin 20
    li t0, 0x3c00
    sh t0, 0(a1)
    site 20
    flh ft0, 0(a1)
    fcvt.s.h ft1, ft0
    fcvt.h.s ft2, ft1, rne
    fsh ft2, 2(a1)
    fsd ft0, 0(a0)
    fsd ft1, 8(a0)
    finish 20

    begin 21
    li t0, 0x5678
    site 21
    xor t1, a2, t0
    site and
    and t2, t1, t0
    site add
    add t3, t2, a2
    sd t3, 0(a0)
    finish 21

    begin 22
    csrr t0, vlenb
    vsetivli t1, 9, e32, m1, tu, mu
    sd t0, 0(a0)
    sd t1, 8(a0)
    vid.v v8
    site 22
    vadd.vi v9, v8, 7
    addi t2, a0, 16
    vse32.v v9, (t2)
    finish 22

    begin 23
    li t0, 0xc0003c00
    sw t0, 0(a1)
    vsetivli zero, 2, e16, m1, tu, mu
    vle16.v v8, (a1)
    site 23
    vfwcvt.f.f.v v10, v8
    vfncvt.f.f.w v12, v10
    vse32.v v10, (a0)
    addi t0, a0, 8
    sd zero, 0(t0)
    vse16.v v12, (t0)
    finish 23

    begin 24
    li t0, 0x018055aa
    li t1, 33
    vsetivli zero, 1, e32, m1, tu, mu
    vmv.v.x v8, t0
    site 24
    vbrev8.v v9, v8
    vrol.vx v10, v8, t1
    vse32.v v9, (a0)
    addi t0, a0, 4
    vse32.v v10, (t0)
    finish 24

    begin 25
    vsetivli zero, 8, e32, m1, tu, mu
    vid.v v8
    /* VMSET reads both operands of the self-XNOR. Seed the active byte on
     * each invocation, including the first access after randomized reset. */
    site mask_init
    vmv.s.x v0, zero
    site mask
    vmset.m v0
    li t0, 0x5678
    site 25
    vxor.vx v9, v8, a2, v0.t
    site vand
    vand.vx v10, v9, t0, v0.t
    site vadd
    vadd.vv v11, v10, v8, v0.t
    vse32.v v11, (a0)
    vmv.x.s t0, v0
    andi t0, t0, 255           /* Mask tails are agnostic. */
    sd t0, 32(a0)
    finish 25

    begin 26
    li t0, 0x55
    .irp n,2,3,4,5
    mv t1, x\n
    site ntl_\n
    .4byte 0x33 | (\n << 20)
    site hint_\n
    .2byte 0x9002 | (\n << 2)
    xor t2, t1, x\n
    sd t2, 8*(\n-2)(a0)
    .endr
    .globl site_26
    .set site_26, site_ntl_2
    finish 26

    begin 27
    mv t6, a0
    .macro conditional tag, input
    li t0, 9
    li t1, \input
    site eqz_\tag
    czero.eqz t0, t0, t1
    sd t0, 0(t6)
    li t0, 9
    site nez_\tag
    czero.nez t1, t0, t1
    sd t1, 8(t6)
    addi t6, t6, 16
    .endm
    site 27
    conditional zero, 0
    conditional one, 1
    conditional high, (1<<63)
    finish 27

    /* Every destination has an immediately dependent reader, including x0. */
    .macro mop kind, n, rd
    li t0, 11
    li t1, 12
    li t2, 13
    site \kind\()_\n\()_\rd
    .ifc \kind,r
    mop.r.\n x\rd, t0
    .else
    mop.rr.\n x\rd, t0, t1
    .endif
    site use_\kind\()_\n\()_\rd
    addi t3, x\rd, 0
    sd t3, 0(t6)
    addi t6, t6, 8
    .endm

    begin 28
    mv t6, a0
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    .irp rd,7,0,5
    mop r, \n, \rd
    .endr
    .endr
    .irp n,0,1,2,3,4,5,6,7
    .irp rd,7,0,5,6
    mop rr, \n, \rd
    .endr
    .endr
    .globl site_28
    .set site_28, site_r_0_7
    finish 28

    begin 29
    mv t6, ra
    mv t5, gp
    mv t4, s1
    .irp n,1,3,5,7,9,11,13,15
    li x\n, \n
    site cmop_\n
    .2byte 0x6001 | (\n << 7)
    sd x\n, 4*(\n-1)(a0)
    .endr
    mv s1, t4
    mv gp, t5
    mv ra, t6
    .globl site_29
    .set site_29, site_cmop_1
    finish 29

    begin 30
    li a2, 7
    li a3, 9
    li a4, -1
    li a5, -128
    .option push
    .option rvc
    .option arch, +zcb
    site 30
    c.mul a2, a3
    c.zext.w a4
    c.sb a5, 0(a1)
    c.lbu a5, 0(a1)
    c.sh a4, 2(a1)
    c.lh a3, 2(a1)
    .option pop
    sd a2, 0(a0)
    sd a4, 8(a0)
    sd a5, 16(a0)
    sd a3, 24(a0)
    finish 30

    begin 31
    li t0, 0x3fc00000
    fmv.w.x ft0, t0
    fsflags zero
    site 31
    fli.s ft1, 1.0
    fround.s ft2, ft0, rne
    frflags t1
    fsflags zero
    froundnx.s ft3, ft0, rne
    frflags t2
    fsd ft1, 0(a0)
    fsd ft2, 8(a0)
    fsd ft3, 16(a0)
    sd t1, 24(a0)
    sd t2, 32(a0)
    fsflags zero
    finish 31

    begin 32
    site 32
    wrs.sto
    site nto
    wrs.nto
    finish 32

    begin 33
    or t0, a1, a2
    or t1, a1, a3
    li t2, 77
    site 33
    sd t2, 0(t0)
    site tagged_load
    ld t3, 0(t1)
    sd t3, 0(a0)
    finish 33

    begin 34
    site 34
    .2byte 0x6201
    finish 34

    .macro counter id, addr
    begin \id
    li t0, 85
    site \id
    csrr t0, \addr
    sd t0, 0(a0)
    finish \id
    .endm
    counter 35, 0xc00
    counter 36, 0xc01
    counter 37, 0xc02
    counter 38, 0xc03

    .macro cache id, kind
    begin \id
    site \id
    cbo.\kind (a1)
    fence
    finish \id
    .endm
    cache 39, clean
    cache 40, flush
    cache 41, inval
    cache 42, zero

    begin 43
    lr.d t0, (a1)
    site 43
    wrs.nto
    finish 43

    begin 44
    lr.d t0, (a1)
    site 44
    wrs.sto
    finish 44

    begin 45
    site 45
    wrs.sto
    finish 45

    begin 46
    site 46
    wrs.nto
    finish 46
    .option pop
