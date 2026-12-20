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

/* Only these two original halfwords arm the M recovery path. */
#define SPIKE_RECOVERY
    .macro recover name,raw,reg,sentinel
    mv s4,s0
    mv s5,s1
    li a2,\sentinel
    lla a0,scratch
    lla s6,op_\name
    lla s7,site_\name
    lla s8,recover_\name
    li s9,\raw
    li s10,1
    call op_\name
    bnez s10,failed
    bne \reg,a2,failed
    ld t0,0(a0)
    bne t0,a2,failed
    mv s0,s4
    mv s1,s5
    sd t0,24(s1)
    .endm

    .macro run_case id,p
    .if \id==300
        .if \p==2
        recover illegal,0,s0,0x8877665544332208
        .else
        recover reserved,4,s1,0x9988776655443309
        .endif
    .elseif \id==301 || \p==9
        li t0,0x6767676767676767
        sd t0,-16(s2)
        sd t0,-8(s2)
        sd t0,32(s2)
        sd t0,40(s2)
        lla t0,scratch
        li t1,0xa5000000
        li t2,0x3c000000
        .irp i,0,1,2,3,4,5,6,7
        sw t1,4*\i(t0)
        sw t2,32+4*\i(t0)
        .if \p==1
        sw t1,4*\i(s2)
        .else
        sw t2,4*\i(s2)
        .endif
        addi t1,t1,1
        addi t2,t2,17
        .endr
        vsetivli zero,8,e32,m1,tu,mu
        vle32.v v8,(t0)
        addi t0,t0,32
        vle32.v v12,(t0)
        mv a1,s2
        li a2,7
        li a3,3
        .if \p==9
        li a2,16
        call op_type
        .elseif \p==1
        call op_store
        .else
            .if \p==2
            li a3,7
            .endif
        call op_load
        .endif
        csrr t0,vl
        csrr t1,vstart
        sd t0,8(s1)
        sd t1,16(s1)
        .if \p==9
        csrr t0,vtype
        .else
        vmv.x.s t0,v0
        andi t0,t0,255
        .endif
        sd t0,0(s1)
        addi t0,s1,24
        .if \p==1
        vs1r.v v12,(t0)
        .else
        vs1r.v v8,(t0)
        .endif
        .irp i,0,8,16,24,32,40,48,56
        ld t1,\i-16(s2)
        sd t1,\i+56(s1)
        .endr
    .elseif \p==7
        li t0,0x3e800000
        fmv.w.x f0,t0
        li t0,0x3f800000
        fmv.w.x f1,t0
        li t0,0x33800000
        fmv.w.x f2,t0
        csrwi fcsr,8
        call op_dyn
        fsd f0,0(s1)
        frcsr t0
        sd t0,8(s1)
    .else
        mv a0,s1
        .if \p==0
        call op_mop
        .else
        call op_addi
        .endif
    .endif
    .endm
#include "../rva23_u_exec/reference.inc"
    .text
    .balign 4
reference_trap:
    /* Trap scratch is private. Save every temporary touched here. */
    addi sp,sp,-32
    sd t0,0(sp)
    sd t1,8(sp)
    sd t2,16(sp)
    li t0,1
    bne s10,t0,failed
    li s10,0
    csrr t0,mcause
    li t1,2
    bne t0,t1,failed
    sd t0,0(s5)
    csrr t0,mepc
    bne t0,s7,failed
    lhu t1,0(t0)
    bne t1,s9,failed
    sub t2,t0,s6
    sd t2,8(s5)
    addi t0,t0,2
    bne t0,s8,failed
    sub t2,t0,s6
    sd t2,16(s5)
    csrw mepc,t0
    ld t0,0(sp)
    ld t1,8(sp)
    ld t2,16(sp)
    addi sp,sp,32
    mret
