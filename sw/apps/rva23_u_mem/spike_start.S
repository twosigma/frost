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

/* The reference uses contiguous scratch. Split accesses compare effects
 * only. Cache permissions and the physical synonym are target observations. */
    .macro run_case id,p
    lla t0,guards
    li t1,59
    li t2,192
1:  sb t1,0(t0)
    addi t0,t0,1
    addi t1,t1,29
    addi t2,t2,-1
    bnez t2,1b
    lla a0,scratch
    mv a1,s2
    .if \id==200
        .if \p==1
        lbu t0,32(a1)
        ori t0,t0,128
        sb t0,32(a1)
        addi a1,a1,29
        call op_word
        .elseif \p==2
        addi a1,a1,61
        call op_double
        .elseif \p==3
        addi a1,a1,-3
        call op_double
        .elseif \p==4
        addi a1,a1,1
        call op_single
        .else
        addi a1,a1,1
        call op_half
        .endif
        ld t0,0(a0)
        sd t0,0(s1)
        addi t0,s1,8
    .elseif \id==201
        li t0,0xdeadbeef80000002
        sd t0,0(a1)
        lla t0,amo_table
        ld t0,8*\p(t0)
        jalr ra,0(t0)
        ld t0,0(a0)
        sd t0,0(s1)
        .if (\p&1)
        ld t0,0(s2)
        .else
        lwu t0,0(s2)
        .endif
        sd t0,8(s1)
        addi t0,s1,16
    .elseif \id==202
        .if \p==0
        call op_lrw
        lwu t1,0(s2)
        .elseif \p==1
        call op_lrd
        ld t1,0(s2)
        .else
        call op_twice
        ld t1,0(s2)
        .endif
        sd t1,16(s1)
        ld t0,0(a0)
        seqz t0,t0
        sd t0,0(s1)
        ld t0,16(a0)
        addi t0,t0,-1
        li t1,64
        bgeu t0,t1,failed
        lla t1,attempts
        addi t0,t0,1
        sd t0,8*\p(t1)
        .if \p==2
        ld t0,8(a0)
        seqz t0,t0
        .else
        li t0,0xa5a5a5a5a5a5a5a5
        .endif
        sd t0,8(s1)
        addi t0,s1,24
    .elseif \p==0
        sw zero,64(a1)
        call op_publish
        bnez t2,failed
        ld t0,24(a0)
        sd t0,0(s1)
        ld t0,40(a0)
        sd t0,8(s1)
        ld t0,48(a0)
        sd t0,16(s1)
        addi t0,s1,24
    .else
        mv a2,a1
        call op_fetch
        ld t0,40(a0)
        sd t0,0(s1)
        ld t0,48(a0)
        sd t0,8(s1)
    .endif
    .if \id!=204 || \p==0
        lla t1,guards
        li t2,24
2:      ld t3,0(t1)
        sd t3,0(t0)
        addi t0,t0,8
        addi t1,t1,8
        addi t2,t2,-1
        bnez t2,2b
    .endif
    .endm
#include "../rva23_u_exec/reference.inc"
attempts: .zero 24
    .data
    .balign 8
amo_table:
    .dword op_swapw,op_swapd,op_addw,op_addd,op_xorw,op_xord
    .dword op_andw,op_andd,op_orw,op_ord,op_minw,op_mind
    .dword op_maxw,op_maxd,op_minuw,op_minud,op_maxuw,op_maxud
