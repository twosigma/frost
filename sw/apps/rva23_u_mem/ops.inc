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

    .option arch,+zicbom,+zicboz,+zicbop,+zawrs
    .macro leaf name
    .globl op_\name
op_\name:
    .endm
    .macro done name
    ret
end_\name:
    .endm

    .macro split name,load,store
    leaf \name
    li t1,0xfedcba9876543210
site_\name:
    \load t0,0(a1)
next_\name:
    sd t0,0(a0)
store_\name:
    \store t1,0(a1)
after_\name:
    addi t2,zero,1
    done \name
    .endm
    split half,lhu,sh
    split word,lw,sw
    split double,ld,sd
    leaf single
    li t1,0x76543210
    fmv.w.x f1,t1
site_single:
    flw f0,0(a1)
next_single:
    fsd f0,0(a0)
store_single:
    fsw f1,0(a1)
after_single:
    addi t2,zero,1
    done single
    leaf denied
    li t1,0xfedcba9876543210
site_denied:
    sd t1,0(a1)
next_denied:
    unimp
end_denied:

    leaf vload
    addi t1,a0,64
    vle32.v v8,(t1)
site_config:
    vsetivli zero,8,e32,m1,tu,mu
site_seed:
    vmv.s.x v0,zero
site_mask:
    vmset.m v0
site_vload:
    vle32.v v8,(a1),v0.t
site_extract:
    vmv.x.s t0,v0
site_byte:
    andi t0,t0,255
    csrr t2,vl
site_length:
    addi t2,t2,0
    vse32.v v8,(t1)
    .irp i,0,1,2,3,4,5,6,7
    lwu t0,4*\i(t1)
    sd t0,8*\i(a0)
    .endr
    done vload
    leaf vstore
    addi t1,a0,64
    vle32.v v8,(t1)
    li t1,0xb5
    vmv.s.x v0,t1
site_vstore:
    vse32.v v8,(a1),v0.t
    vmv.x.s t0,v0
    andi t0,t0,255
    sd t0,32(a0)
    done vstore

    .macro atomic name,op
    leaf \name
    li t1,0x7fffffff
site_\name:
    \op t0,t1,(a1)
    sd t0,0(a0)
    done \name
    .endm
    .macro pair op,rl
    atomic \op\()w,amo\op\().w\rl
    .ifb \rl
    atomic \op\()d,amo\op\().d.aq
    .else
    atomic \op\()d,amo\op\().d.aqrl
    .endif
    .endm
    pair swap
    pair add,.rl
    pair xor
    pair and,.rl
    pair or
    pair min,.rl
    pair max
    pair minu,.rl
    pair maxu

    .macro loop name,width
    leaf \name
    li t1,0xfedcba9876543210
    not t5,t1
    li t3,64
    li t4,0
1:  addi t4,t4,1
site_lr_\name:
    lr.\width\().aq t2,(a1)
site_sc_\name:
    sc.\width\().rl t0,t1,(a1)
    beqz t0,2f
    bltu t4,t3,1b
    unimp
2:
    .ifc \name,twice
site_second:
    sc.d t6,t5,(a1)
    sd t6,8(a0)
    .endif
    sd t0,0(a0)
    sd t4,16(a0)
    done \name
    .endm
    loop lrw,w
    loop lrd,d
    loop twice,d
    leaf badlr
site_badlr:
    lr.d t0,(a1)
    done badlr
    leaf badsc
site_goodlr:
    lr.d t1,(a2)
site_badsc:
    sc.d t0,t1,(a1)
    done badsc
    leaf badamo
site_badamo:
    amoadd.d t0,a2,(a1)
    done badamo
    leaf wait
    sc.d t1,zero,(a1)
site_wait:
    wrs.nto
next_wait:
    addi t0,zero,7
    sd t0,0(a0)
    done wait
    leaf alias
    li t1,0x123456789abcdef0
site_alias_lr:
    lr.d t2,(a1)
site_alias_sc:
    sc.d t0,t1,(a2)
site_mid:
    ld t3,0(a1)
    sd t0,24(a0)
    sd t3,32(a0)
    j op_lrd
end_alias:
    .macro block name
    leaf \name
site_\name:
    cbo.\name (a1)
    fence rw,rw
    .ifnc \name,zero
site_low_\name:
    ld t0,0(a1)
site_high_\name:
    ld t1,32(a1)
    sd t0,24(a0)
    sd t1,32(a0)
    .endif
    done \name
    .endm
    block zero
    block clean
    block flush
    block inval
    leaf hints
    .irp r,a1,a2
    .irp op,i,r,w
site_prefetch_\r\()_\op:
    prefetch.\op 0(\r)
    .endr
    .endr
    done hints

    .macro producer name
    leaf \name
    li t0,0x123456789abcdef0
    li t1,0xfedcba9876543210
site_first_\name:
    sd t0,0(a1)
site_second_\name:
    sd t1,32(a1)
site_fence_\name:
    fence rw,rw
    .endm
    producer copy
    done copy
    producer publish
    li t0,1
    addi t1,a1,64
site_release:
    amoswap.w.rl t2,t0,(t1)
site_acquire:
    amoadd.w.aq t3,zero,(t1)
site_payload0:
    ld t4,0(a1)
site_payload1:
    ld t5,32(a1)
    sd t3,24(a0)
    sd t4,40(a0)
    sd t5,48(a0)
    done publish
    leaf fill
    .irp i,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15
site_fill\i:
    lwu t0,4*\i(a1)
    sw t0,64+4*\i(a0)
    .endr
    done fill

    .macro publish_insn n
    li t1,(\n<<20)+0x293
site_write\n:
    sw t1,0(a2)
site_fence\n:
    fence rw,rw
site_ifence\n:
    fence.i
site_call\n:
    jalr ra,0(a1)
site_back\n:
    sd t0,32+8*\n(a0)
site_rx\n:
    ld t1,0(a1)
site_rw\n:
    ld t2,0(a2)
    .irp i,0,8,16,24,32,40,48,56
    ld t3,\i(a1)
    sd t3,64*\n+\i(a0)
    .endr
    .endm
    leaf fetch
    mv t6,ra
    li t1,0x8067
site_return:
    sw t1,4(a2)
    publish_insn 1
    publish_insn 2
    mv ra,t6
    done fetch
template1:
    .word 0x00100293,0x00008067
template2:
    .word 0x00200293,0x00008067
