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


    .option arch,+zicbom,+zicboz,+zicbop
    .macro leaf name
    .globl op_\name
op_\name:
    .endm

    /* Six observation registers per call: the link registers t0..t2 and the pad results t3..t5. */
    .macro obs off
    sd t0, \off(a0)
    sd t1, \off+8(a0)
    sd t2, \off+16(a0)
    sd t3, \off+24(a0)
    sd t4, \off+32(a0)
    sd t5, \off+40(a0)
    .endm

    /* Call published code, replace one aligned parcel with a store, fence and call again, then
     * replace the same bytes with a coherent DMA copy of a staged block, fence and call a third time.
     * The code page is executed through one alias and written through another. */
    .macro pub name,store
    leaf \name
    ld s1, 0x700(a0)
    ld s2, 0x708(a0)
    ld s3, 0x710(a0)
    ld s4, 0x718(a0)
    ld s5, 0x720(a0)
    ld s6, 0x728(a0)
    mv s0, ra
    li t0, 0x1a1
    li t1, 0x1a2
    li t2, 0x1a3
    li t3, 0x1a4
    li t4, 0x1a5
    li t5, 0x1a6
site_call0_\name:
    jalr ra, 0(s1)
site_back0_\name:
    obs 0
site_write_\name:
    \store s3, 0(s2)
site_fence1_\name:
    fence rw,rw
site_ifence1_\name:
    fence.i
site_call1_\name:
    jalr ra, 0(s1)
site_back1_\name:
    obs 48
    sw s5, 8(s4)
    sw s6, 12(s4)
    li a1, 64
    sw a1, 16(s4)
    sw zero, 20(s4)
    sw zero, 24(s4)
    sw zero, 28(s4)
    sw zero, 32(s4)
    fence w,o
    li a1, 1
site_start_\name:
    sw a1, 0(s4)
    li a2, 16384
1:  lw a3, 0(s4)
    andi a4, a3, 1
    beqz a4, 2f
    addi a2, a2, -1
    bnez a2, 1b
2:  fence i,rw
    sd a3, 144(a0)
    sw a1, 4(s4)
site_fence2_\name:
    fence rw,rw
site_ifence2_\name:
    fence.i
site_call2_\name:
    jalr ra, 0(s1)
site_back2_\name:
    obs 96
    mv ra, s0
    ret
    .endm
    pub pubh,sh
    pub pubw,sw

    /* A synchronized 32-bit instruction whose halves lie in different pages. */
    leaf split
    ld s1, 0x700(a0)
    ld s2, 0x708(a0)
    ld s3, 0x710(a0)
    ld s4, 0x718(a0)
    ld s5, 0x720(a0)
    mv s0, ra
    li t3, 0x1a4
site_split_lo:
    sh s4, 0(s2)
site_split_hi:
    sh s5, 0(s3)
site_split_fence:
    fence rw,rw
site_split_ifence:
    fence.i
site_split_call:
    jalr ra, 0(s1)
site_split_back:
    sd t3, 0(a0)
    mv ra, s0
    ret

    /* Dirty both sectors of one block through the cache, apply one management operation at
     * the address in a2, then read the block back through the cache and through a non-cacheable
     * alias. */
    .macro cbo_dirty i,name
    ld t0, 8*\i(a1)
    xor t0, t0, t6
site_ds\i\()_\name:
    sd t0, 8*\i(a1)
    .endm
    .macro cbo_back i,name
site_rb\i\()_\name:
    ld t0, 8*\i(a1)
    sd t0, 16+8*\i(a0)
    .endm
    /* The same block through a non-cacheable alias in a3. Its read reaches the home through the
     * coherent ingress, so it sees the latest bytes, not only the ones written back to memory. */
    .macro cbo_mem i,name
site_mv\i\()_\name:
    ld t0, 8*\i(a3)
    sd t0, 80+8*\i(a0)
    .endm
    .macro cbo name
    leaf cbo_\name
    mv s0, ra
    li t6, 0x8080808080808080
    .irp i,0,1,2,3,4,5,6,7
    cbo_dirty \i,\name
    .endr
site_pre_\name:
    ld t1, 0(a1)
    ld t2, 32(a1)
    sd t1, 0(a0)
    sd t2, 8(a0)
site_\name:
    cbo.\name (a2)
site_fence_\name:
    fence rw,rw
    .irp i,0,1,2,3,4,5,6,7
    cbo_back \i,\name
    .endr
    .irp i,0,1,2,3,4,5,6,7
    cbo_mem \i,\name
    .endr
    mv ra, s0
    ret
    .endm
    cbo clean
    cbo flush
    cbo inval
    cbo zero

    /* Read, replace and read back eight doublewords through the current attribute. The cacheable
     * variant flushes before the fence that separates it from the next attribute. */
    .macro attr_old i,name
site_aold\i\()_\name:
    ld t0, 8*\i(a1)
    sd t0, 8*\i(a0)
    .endm
    .macro attr_write i,name
    addi t0, s1, \i
site_awr\i\()_\name:
    sd t0, 8*\i(a1)
    .endm
    .macro attr_read i,name
site_ard\i\()_\name:
    ld t0, 8*\i(a1)
    sd t0, 64+8*\i(a0)
    .endm
    .macro attr name,flush
    leaf \name
    mv s0, ra
    ld s1, 0x700(a0)
    .irp i,0,1,2,3,4,5,6,7
    attr_old \i,\name
    .endr
    .irp i,0,1,2,3,4,5,6,7
    attr_write \i,\name
    .endr
    .irp i,0,1,2,3,4,5,6,7
    attr_read \i,\name
    .endr
    .if \flush
site_aflush_\name:
    cbo.flush (a1)
    .endif
site_afence_\name:
    fence iorw,iorw
    mv ra, s0
    ret
    .endm
    attr attr,0
    attr attr_flush,1

    /* Alias and attribute faults leave the destination and memory untouched. */
    leaf ncload
    li t0, 0x1c0
site_ncload:
    ld t0, 0(a1)
    unimp
    leaf amo
    li t0, 0x1c0
    li t1, 1
site_amo:
    amoadd.d t0, t1, (a1)
    unimp
    leaf lr
    li t0, 0x1c0
site_lr:
    lr.d t0, (a1)
    unimp

    /* Hints never trap or touch the block, including on a revoked mapping. */
    leaf hints
    mv s0, ra
    ld s1, 0x700(a0)
    li t6, 0x8080808080808080
    .irp i,0,1,2,3,4,5,6,7
    ld t0, 8*\i(a1)
    xor t0, t0, t6
    sd t0, 8*\i(a1)
    .endr
site_hint_i_valid:
    prefetch.i 0(a1)
site_hint_r_valid:
    prefetch.r 0(a1)
site_hint_w_valid:
    prefetch.w 0(a1)
site_hint_i_revoked:
    prefetch.i 0(s1)
site_hint_r_revoked:
    prefetch.r 0(s1)
site_hint_w_revoked:
    prefetch.w 0(s1)
site_hint_w_dirty:
    prefetch.w 32(a1)
    .irp i,0,1,2,3,4,5,6,7
    ld t0, 8*\i(a1)
    sd t0, 8*\i(a0)
    .endr
    mv ra, s0
    ret

    /* A RAM-backed doorbell: payload, device-output fence, then the flag in another block. */
    leaf door
    mv s0, ra
    li t6, 0x1122334455667788
    li t1, 1
    .irp i,0,1,2,3,4,5,6,7
    addi t0, t6, \i
site_dp\i:
    sd t0, 8*\i(a1)
    .endr
site_fence_oo:
    fence o,o
site_flag:
    sd t1, 0(a2)
    ld t2, 0(a2)
    ld t3, 56(a1)
    sd t2, 0(a0)
    sd t3, 8(a0)
    mv ra, s0
    ret

    /* DMA start from S or U mode. Dirty a block through the cache, issue the ordering fence under
     * test, start the engine through its mapped registers, wait for completion, issue the completion
     * fence and acknowledge. The engine must copy the dirty bytes. The fence sets are pb,sb and
     * pa,sa. */
    .macro dmaop name,pb,sb,pa,sa
    leaf \name
    ld s1, 0x700(a0)
    ld s2, 0x708(a0)
    ld s3, 0x710(a0)
    mv s0, ra
    li t6, 0x8080808080808080
    .irp i,0,1,2,3,4,5,6,7
    cbo_dirty \i,\name
    .endr
    sw s2, 8(s1)
    sw s3, 12(s1)
    li t1, 64
    sw t1, 16(s1)
    sw zero, 20(s1)
    sw zero, 24(s1)
    sw zero, 28(s1)
    sw zero, 32(s1)
site_pre_\name:
    fence \pb,\sb
    li t1, 1
site_start_\name:
    sw t1, 0(s1)
    li a2, 16384
1:  lw a3, 0(s1)
    andi a4, a3, 1
    beqz a4, 2f
    addi a2, a2, -1
    bnez a2, 1b
2:
site_post_\name:
    fence \pa,\sa
    sd a3, 0(a0)
    sw t1, 4(s1)
    mv ra, s0
    ret
    .endm
    dmaop dma_ow,w,o,i,r
    dmaop dma_ww,w,w,r,r
    dmaop dma_full,iorw,iorw,iorw,iorw

    /* Assembler-encoded reference images for the independent parcel encoders. */
    .option push
    .option rvc
    .balign 4
    .globl ref_images
ref_images:
    .irp d,128,324,520
ref_cj_p\d:
    c.j .+\d
ref_cj_m\d:
    c.j .-\d
    .endr
    .balign 4
    .irp d,128,324,520
ref_jal5_p\d:
    jal t0, .+\d
ref_jal6_m\d:
    jal t1, .-\d
    .endr
    .option pop
