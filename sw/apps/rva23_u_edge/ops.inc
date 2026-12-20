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

    .macro short name,parcel,reg
    .globl op_\name,site_\name,recover_\name
op_\name:
    mv \reg,a2
site_\name:
    .2byte \parcel
recover_\name:
    addi t1,\reg,0
    sd t1,0(a0)
    ret
end_\name:
    .endm
    short breakpoint,0x9002,t0
    short illegal,0x0000,s0
    short reserved,0x0004,s1
    .balign 4
    .globl op_csr,site_csr,op_read,op_write,op_split,op_supervisor,split_code
op_csr:
site_csr:
    .word 0x100022f3
recover_csr:
    addi t1,t0,0
    sd t1,0(a0)
    ret
end_csr:
op_read:
site_read:
    ld t0,0(a1)
    ret
end_read:
op_write:
site_write:
    sd t0,0(a1)
    ret
end_write:
op_split:
    mv t6,ra
site_jump:
    jalr ra,0(a1)
recover_jump:
    sd t0,0(a0)
    mv ra,t6
    ret
end_split:
split_code:
    .word 0x00100293,0x00008067
op_supervisor:
    ebreak
end_supervisor:

    .macro masked name,op,reg
    .globl op_\name
op_\name:
    li t0,0xb5
    vsetivli zero,8,e32,m1,tu,mu
    vmv.s.x v0,t0
    vsetvli zero,a2,e32,m1,tu,mu
    csrw vstart,a3
site_\name:
    \op \reg,(a1),v0.t
    ret
end_\name:
    .endm
    masked load,vle32.v,v8
    masked store,vse32.v,v12

    .macro all_on name
config_\name:
    vsetivli zero,8,e32,m1,tu,mu
seed_\name:
    vmv.s.x v0,zero
mask_\name:
    vmset.m v0
    .endm
    .macro crossing name,op,reg
    .globl op_\name,site_\name
op_\name:
    all_on \name
site_\name:
    \op \reg,(a1),v0.t
    ret
end_\name:
    .endm
    crossing retry_load,vle32.v,v8
    crossing retry_store,vse32.v,v12
    .globl op_prefix,op_fof
op_prefix:
    li t0,7
    vmv.s.x v0,t0
site_prefix:
    vle32.v v8,(a1),v0.t
    ret
end_prefix:
op_fof:
site_fof:
    vle32ff.v v8,(a1)
    ret
end_fof:

    .globl op_stride,site_stride,after_stride,wait_end,success,op_mop,op_addi
op_stride:
    nop
    nop
    nop
site_stride:
    vlse32.v v8,(a1),a2,v0.t
after_stride:
    rdtime t2
1:  lw t0,0(a0)
    bnez t0,success
    addi a3,a3,-1
    bnez a3,1b
wait_end:
    unimp
success:
    ecall
end_stride:
op_mop:
    mv t6,ra
    li ra,0x1234
site_mop:
    .2byte 0x6081
recover_mop:
    mv t1,ra
    sd t1,0(a0)
    mv ra,t6
    ret
end_mop:
op_addi:
    li t0,7
site_addi:
    .2byte 0x0285
recover_addi:
    mv t1,t0
    sd t1,0(a0)
    ret
end_addi:
    .balign 4
    .macro fp name,bits
    .globl op_\name
op_\name:
site_\name:
    .word \bits
    ret
end_\name:
    .endm
    fp rm5,0x0020d053
    fp rm6,0x0020e053
    fp dyn,0x0020f053

    .globl op_type,op_alu
op_type:
    li t1,8
site_type:
    vsetvl t0,t1,a2
site_dependent:
    .word 0x0205e407
    ret
end_type:
op_alu:
site_good:
    .word 0x02320157
    vse32.v v2,(a0)
    .irp i,0,1,2,3,4,5,6,7
site_lane\i:
    lwu t0,4*\i(a0)
    .endr
    addi t0,a0,64
    vle32.v v2,(t0)
    csrwi vstart,1
site_bad:
    .word 0x02320157
    ret
end_alu:

#ifndef RVA23_REFERENCE
    .pushsection .text,"ax"
    .globl prepare_mask,calibrate,timed_arm,arm_marker,mask_byte
prepare_mask:
    all_on stride
    ret
mask_byte:
    vmv.x.s t0,v0
site_byte:
    andi a0,t0,255
    ret

/* Both comparators are programmed by the same three instructions. Calibration
 * returns to a linked S label with STIE masked. The scored arm has U SPP. */
    .macro arm
    rdtime t3
    add t4,t3,t5
    csrw 0x14d,t4
    sret
    .endm
calibrate:
    li t0,0x100
    csrs sstatus,t0
    lla t0,calibration_prefix
    csrw sepc,t0
    li a2,512
    li t5,1
    arm
calibration_prefix:
    nop
    nop
    nop
calibration_load:
    vlse32.v v8,(a1),a2,v0.t
    rdtime t0
    sd t3,0(a0)
    sd t0,8(a0)
    ret
timed_arm:
    mv t5,a0
    lla t0,s_frame
    csrw sscratch,t0
    li t0,0x102
    csrc sstatus,t0
    li t0,32
    csrs sie,t0
    lla t0,op_stride
    li t1,0x100000000
    add t0,t0,t1
    csrw sepc,t0
    li sp,0x40004000
    li a0,0x40003000
    li a1,0x40000000
    li a2,512
    li a3,8192
arm_marker:
    xori t0,t5,90
    arm
    .popsection
#endif
