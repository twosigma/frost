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

/* Keep all extended operations in this object. The signal entry records
 * the kernel SP and VDSO return address before any compiler prologue. */
    .attribute stack_align,16
    .text
    .option push
    .option norvc
    .option norelax
    .option arch,+v
    .globl site_first_v, site_second_v, state_live, state_wait, state_end
    .globl signal_entry, fill_trash, first_use, policy_load
signal_entry:
    mv a3,sp
    mv a4,ra
    tail receive_frame

    .globl policy_store
policy_store:
    sd a1,0(a0)
    ret
policy_load:
    ld a0,0(a0)
    ret

first_use:
    mv t2,a0
    li a0,0
    rdtime t3
    sd t3,0(a1)
site_first_v:
    .word 0x00807557
    beqz a0,1f
    rdtime t3
    sd t3,8(a1)
    csrr t0,vlenb
    sd t0,0(t2)
    bgtu t0,a2,1f
    slli t1,t0,3
    addi t0,t2,16
    .irp n,0,8,16,24
    vs8r.v v\n,(t0)
    add t0,t0,t1
    .endr
    rdtime t3
    sd t3,16(a1)
site_second_v:
    vsetivli t1,7,e32,m1,tu,mu
    sd t1,8(t2)
    rdtime t3
    sd t3,24(a1)
1:  ret

    .macro dump
    frcsr t0
    sd t0,0(a1)
    .irp n,vstart,vl,vtype,vcsr,vlenb
    csrr t0,\n
    addi a1,a1,8
    sd t0,0(a1)
    .endr
    addi a1,a1,8
    csrwi vstart,0
    .irp i,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    fsd f\i,8*\i(a1)
    .endr
    slli t1,t0,3
    addi t0,a1,256
    .irp i,0,8,16,24
    vs8r.v v\i,(t0)
    add t0,t0,t1
    .endr
    .endm

fill_trash:
    mv a1,a0
    csrwi vstart,0
    vsetvli t0,zero,e8,m8,tu,mu
    .irp i,0,8,16,24
    vmv.v.i v\i,-1
    .endr
    fmv.d.x f17,zero
    csrwi vcsr,7
    csrwi fcsr,0
    dump
    ret

/* Preserve the hard-float ABI outside the measured interval. */
state_live:
    addi sp,sp,-112
    .irp i,0,1,2,3,4,5,6,7,8,9,10,11
    fsd fs\i,8*\i(sp)
    .endr
    frcsr t0
    sd t0,96(sp)
    csrwi vstart,0
    csrr t1,vlenb
    slli t1,t1,3
    addi t0,a0,304
    .irp i,0,8,16,24
    vl8re8.v v\i,(t0)
    add t0,t0,t1
    .endr
    .irp i,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    fld f\i,48+8*\i(a0)
    .endr
    ld t0,0(a0)
    csrw fcsr,t0
    ld t0,16(a0)
    ld t1,24(a0)
    vsetvl zero,t0,t1
    ld t0,32(a0)
    csrw vcsr,t0
    ld t0,8(a0)
    csrw vstart,t0
    rdtime t0
    sd t0,8(a2)
    fence rw,w
    sd a4,0(a2)
state_wait:
    ld t0,0(a3)
    bne t0,a4,state_wait
state_end:
    fence r,rw
    rdtime t0
    sd t0,16(a2)
    dump
    .irp i,0,1,2,3,4,5,6,7,8,9,10,11
    fld fs\i,8*\i(sp)
    .endr
    ld t0,96(sp)
    csrw fcsr,t0
    addi sp,sp,112
    ret
    .globl state_after
state_after:
    nop
    .option pop
