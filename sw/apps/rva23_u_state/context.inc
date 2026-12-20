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

/* a0 addresses raw FPRs then all 1024 vector bytes in cached memory.
 * a1 addresses fcsr, vstart, vl, vtype, vcsr and vlenb, in that order. */
    .macro save_bank
    csrw vstart,zero
    .irp n,0,8,16,24
    addi t0,a0,256+32*\n
    vs8r.v v\n,(t0)
    .endr
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    fsd f\n,8*\n(a0)
    .endr
    .endm

    .macro clobber_bank
    csrw vstart,zero
    vsetvli t0,zero,e8,m8,tu,mu
    .irp n,0,8,16,24
    vmv.v.i v\n,-1
    .endr
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    fmv.d.x f\n,zero
    .endr
    csrw fcsr,zero
    csrwi vcsr,7
    fmv.x.d t2,f17
    vmv.x.s t1,v0
    or t2,t2,t1
    csrwi vstart,5
    .endm

    .macro restore_bank
    csrw vstart,zero
    .irp n,0,8,16,24
    addi t0,a0,256+32*\n
    vl8re8.v v\n,(t0)
    .endr
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    fld f\n,8*\n(a0)
    .endr
    ld t0,0(a1)
    csrw fcsr,t0
    ld t0,16(a1)
    ld t1,24(a1)
    vsetvl zero,t0,t1
    ld t0,32(a1)
    csrw vcsr,t0
    ld t0,8(a1)
    csrw vstart,t0
    .endm
