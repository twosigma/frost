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

    .text
    .option push
    .option norelax
    .option norvc
    .option arch,+v
#include "context.inc"
    .globl save_all, restore_all, initial_s, dispatch_s, clobber, site_clobber
save_all:
    save_bank
    ret
restore_all:
    restore_bank
    ret
clobber:
    clobber_bank
site_clobber:
    mv a0,t2
    ret

    .macro privileged
    li sp,0x3c000
    lla gp,__global_pointer$
    .endm

    .macro restore_gprs mode
    csrw \mode\()scratch,sp
    .irp n,1,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    ld x\n,8*\n(sp)
    .endr
    ld sp,16(sp)
    \mode\()ret
    .endm

initial_s:
    csrw sscratch,zero
    privileged
    call start_owner
    j resume_s
dispatch_s:
    rdtime a0
    privileged
    call on_s
    beqz a0,return_m
resume_s:
    lla sp,s_frame
    ld t0,264(sp)
    csrw sepc,t0
    ld t0,280(sp)
    csrw sstatus,t0
    lla t0,delay
    ld t0,0(t0)
    beqz t0,1f
    li t1,32
    csrs sie,t1
    rdtime t1
    add t0,t0,t1
    csrw 0x14d,t0
    lla t1,deadline
    sd t0,0(t1)
1:  restore_gprs s
#ifdef RVA23_RESUME_M
    .globl dispatch_m
dispatch_m:
    privileged
    call on_m
    lla sp,m_frame
    ld t0,264(sp)
    csrw mepc,t0
    ld t0,280(sp)
    csrw mstatus,t0
    restore_gprs m
#endif
    .option pop
