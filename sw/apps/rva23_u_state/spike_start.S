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

#include "context.inc"
    .macro rotation j
    lla a1,scratch
    addi a0,a1,48
    .if \j == 0
    li t0,1
    li t1,1
    li t2,5
    li t3,0
    .elseif \j == 1
    li t0,72
    li t1,3
    li t2,9
    li t3,3
    .else
    li t0,144
    li t1,2
    li t2,7
    li t3,6
    .endif
    sd t0,0(a1)
    sd t1,8(a1)
    sd t2,16(a1)
    li t0,16
    .if (\j)==1
    li t0,17
    .endif
    sd t0,24(a1)
    sd t3,32(a1)
    li t0,0x3ff0000000000015+(\j)*0x100000
    li t1,0
    mv t2,a0
    addi t3,a0,256
2:  sd t0,0(t2)
    addi t0,t0,256
    addi t2,t2,8
    li t4,17
    mul t4,t4,t1
    addi t4,t4,11+81*(\j)
    li t5,32
3:  sb t4,0(t3)
    addi t4,t4,5
    addi t3,t3,1
    addi t5,t5,-1
    bnez t5,3b
    addi t1,t1,1
    li t5,32
    bne t1,t5,2b
    restore_bank
    call snapshot
    clobber_bank
    li t0,-1
    bne t2,t0,failed
    mv a1,s1
    addi a0,s1,48
    restore_bank
    call snapshot
    addi s1,s1,1328
    .endm

    .macro run_case id,phase
    .if \id == 100
    rotation \phase
    rotation ((\phase+1)%3)
    rotation ((\phase+2)%3)
    rotation \phase
    .elseif \id == 101 && \phase == 3
    li t0,0x3c000000
    .irp i,0,1,2,3,4,5,6,7
    sw t0,4*\i(s2)
    addi t0,t0,17
    .endr
    mv a0,s1
    mv a1,s2
    li t0,0x123456789bfee1c4
    sd t0,96(a0)
    call op_vector
    ld t1,104(s1)
    li t2,0xffffffff9bfee1c4
    bne t1,t2,failed
    .irp i,0,1,2,3,4,5,6,7
    lwu t1,64+4*\i(s1)
    lwu t2,4*\i(s2)
    bne t1,t2,failed
    .endr
    .elseif \id == 101
    li t0,0x3f800000
    fmv.w.x f1,t0
    li t0,0x3f000000
    fmv.w.x f2,t0
    csrw fcsr,zero
    call op_fp
    fsd f0,0(s1)
    frcsr t0
    sd t0,8(s1)
    .else
    li t0,0x1122334400000050
    sd t0,0(s2)
    mv a0,s1
    mv a1,s2
    call op_load
    .endif
    .endm
#include "../rva23_u_exec/reference.inc"
    .text
snapshot:
    frcsr t0
    sd t0,0(s1)
    .irp n,vstart,vl,vtype,vcsr,vlenb
    csrr t0,\n
    addi s1,s1,8
    sd t0,0(s1)
    .endr
    addi s1,s1,-40
    addi a0,s1,48
    save_bank
    ret
