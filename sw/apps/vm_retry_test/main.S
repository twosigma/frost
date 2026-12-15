#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

# DDR-only whole-core probes. Emit observations to the low RAM signature
# consumed by cocotb_tests.vm_signature. No C runtime or stack is in use.
# s11 is the output cursor, s10 the L0 table, s9 frame A and s8 its test VA.
# s3..s7 describe the one expected trap. Leave t3..t6 to the handler.
    .option norvc
    .option norelax
    .equ ROOT,  0x81000000
    .equ MID,   0x81001000
    .equ LEAF,  0x81002000
    .equ MID_B, 0x81003000
    .equ LEAF_B,0x81004000
    .equ FRAME, 0x81100000
    .equ OTHER, 0x81101000
    .equ VA,    0x40000000
    .equ UCODE, 0x100000000
    .equ ASID,  17
    .equ SATP_A,(8 << 60) | (ASID << 44) | (ROOT >> 12)
    .equ RW,    0xc7
    .equ X,     8
    .equ U,     16
    .equ G,     32
    .equ MPRV,  0x20000
    .equ SUM,   0x40000
    .equ MXR,   0x80000

    .macro emit reg
    sd \reg, 0(s11)
    addi s11, s11, 8
    .endm

    .macro sample base, off=0
    ld t0, \off(\base)
    emit t0
    .endm

    .macro put base, off, value
    li t0, \value
    sd t0, \off(\base)
    .endm

    # M-mode launch and precise trap return, following rva23_vm_test.
    # U code runs at a distinct alias. On success, require the ecall at
    # the end of this particular body, including the originating privilege.
    .macro run body, mode=1, cause=0, badva=zero, vector=trap
    .ifc \body,fetch
    li t0, VA+192
    .else
    la t0, \body
    .if \mode == 0
    li t1, UCODE
    add t0, t0, t1
    .endif
    .endif
    csrw mepc, t0
    li s4, \mode
    .if \cause
    li s5, \cause
    mv s6, \badva
    mv s7, t0
    .else
    li s5, 8 + \mode
    li s6, 0
    .ifc \body,fetch
    addi s7, t0, 4
    .else
    la s7, \body\()_done
    .if \mode == 0
    add s7, s7, t1
    .endif
    .endif
    .endif
    la s3, .Lreturn\@
    la t0, \vector
    csrw mtvec, t0
    li t0, 0x1800
    csrc mstatus, t0
    slli t0, s4, 11
    csrs mstatus, t0
    mret
.Lreturn\@:
    .endm

    .section .text
    .globl _start
_start:
    la t0, fatal
    csrw mtvec, t0
    csrw mie, zero
    csrw medeleg, zero
    li t0, 0x600
    csrw mstatus, t0              # VS Dirty, TVM/MXR/SUM clear
    li s11, 0x18000
    csrr t0, misa
    srli t0, t0, 21
    andi t0, t0, 1
    emit t0
    csrr t0, vlenb
    emit t0

    # Same HPM events as svinval_test. Count actual D-side walks around
    # the translated load, including a warm-hit control.
    li t0, 6
    csrw mhpmevent6, t0
    csrw mcountinhibit, zero
    li t0, 0x40
    csrw mcounteren, t0

    li s10, LEAF
    li s9, FRAME
    li s8, VA
    li t1, ROOT
    li t2, MID
    put t1, 8, (MID >> 2) | 1
    put t1, 16, (0x80000000 >> 2) | RW | X
    put t1, 48, (0x80000000 >> 2) | RW | X | U
    put t2, 0, (LEAF >> 2) | 1
    li t2, MID_B
    put t2, 0, (LEAF_B >> 2) | 1
    li t2, LEAF_B
    put t2, 0, (OTHER >> 2) | RW | X
    li t0, SATP_A
    csrw satp, t0
    csrr t0, satp
    emit t0
    sfence.vma

    # First require a real page fault. Snapshot the PTE and physical data
    # before editing anything, then execute the very same instruction again.
    .macro ad_case mode, op, flags, cause, off=56
    put s9, 56, 0x314159
    put s10, 0, (FRAME >> 2) | (\flags) | ((1-\mode) * U)
    sfence.vma
    addi a0, s8, \off
    li a2, -1
    li a1, 0x271828
    run \op, \mode, \cause, a0
    sample s10
    sample s9, 56
    ld t0, 0(s10)
    ori t0, t0, 0xc0
    sd t0, 0(s10)
    sfence.vma a0, zero
    run \op, \mode
    .if \cause != 15
    emit a2
    .endif
    sample s9, 56
    sample s10
    .endm

svade:
    put s9, 192, 0x0000007305300613   # addi a2,zero,0x53 / ecall
    fence.i
    .irp mode, 1, 0
    ad_case \mode, fetch, 0x8f, 12, 192
    ad_case \mode, load, 0x87, 13
    ad_case \mode, store, 0x87, 15
    ad_case \mode, store, 0x47, 15
    ad_case \mode, store, 0x07, 15
    .endr

    # Put independent data and instruction tags on the same page. A call
    # through the old or new ITLB translation returns the tag in a3.
    li t1, OTHER
    put s9, 56, 0x11223344
    put t1, 56, 0x55667788
    put s9, 128, 0x0000806703100693   # addi a3,zero,0x31 / ret
    put t1, 128, 0x0000806703200693
    fence rw, rw
    fence.i

    .macro reset_path
    li t1, ROOT
    li t2, MID
    put t1, 8, (MID >> 2) | 1
    put t2, 0, (LEAF >> 2) | 1
    put s10, 0, (FRAME >> 2) | RW | X
    sfence.vma
    .endm

ssccptr:
    # Change one level at a time while resident. Non-leaf edits require
    # rs1=x0. Never flush cache blocks containing page tables.
    .macro redirect where, pte
    reset_path
    li a0, \where
    li a1, \pte
    run remap
    emit a2
    emit a4
    emit a5
    emit a3
    emit a6
    emit a7
    sample a0
    .endm
    redirect LEAF, (OTHER >> 2) | RW | X
    redirect MID, (LEAF_B >> 2) | 1
    redirect ROOT+8, (MID_B >> 2) | 1

    # Same VA in two ASIDs sharing the root, another VA, and a global
    # page. FROST keeps the out-of-scope entries (an implementation check).
    # Compare each ordered SINVAL sequence with the matching SFENCE.VMA.
    .macro scoped op
    reset_path
    put s10, 8, (FRAME >> 2) | RW
    put s10, 16, (FRAME >> 2) | RW | G
    sfence.vma
    li a0, ASID
    li a1, SATP_A
    li a2, SATP_A + (1 << 44)
    li a4, VA+4096
    li a5, VA+8192
    li a6, (OTHER >> 2) | RW | X
    li a7, (OTHER >> 2) | RW | G
    run \op
    emit t1
    emit t2
    emit s0
    emit s1
    emit s2
    emit a3
    emit a4
    emit a5
    emit a6
    emit a7
    .endm

svinval:
    .irp kind, fence, inval
    scoped \kind\()_all
    scoped \kind\()_asid
    scoped \kind\()_va
    scoped \kind\()_both
    .endr
    reset_path

svvptc:
    # Obtain a negative translation first. Publish only V, with no TLB
    # invalidation, satp write or other fence until the retry completes.
    # As in asid_test, allow at most one additional stale fault. Report both
    # its count and elapsed cycles from publication through trap return.
    .macro publish op, cause, off=56, flags=RW
    put s10, 0, (FRAME >> 2) | (\flags - 1)
    put s9, 56, 0x2468
    sfence.vma
    addi a0, s8, \off
    li a2, -1
    li a1, 0x369c
    run \op, 1, \cause, a0
    sample s10
    sample s9, 56
    li s1, 0
    li s2, \cause
    li t0, (FRAME >> 2) | (\flags)
    csrr s0, mcycle
    sd t0, 0(s10)
    run \op, 1, 0, zero, retry
    csrr t0, mcycle
    sub t0, t0, s0
    emit s1
    emit t0
    .if \cause != 15
    emit a2
    .endif
    sample s9, 56
    sample s10
    .endm
    publish fetch, 12, 192, (RW | X)
    publish load, 13
    publish store, 15

    # Use the fence/flush/fence protocol from svpbmt_test when changing
    # attributes for the same line. Perform maintenance via cached PA.
    .macro sync_alias
    fence iorw, iorw
    cbo.flush (s9)
    fence iorw, iorw
    .endm

    .macro alias_fault op, cause
    run \op, 1, \cause, a0
    sync_alias
    sample s9, 56
    .endm

svpbmt:
    li t0, 1 << 62
    csrs menvcfg, t0
    .irp attr, 0, 1, 2, 3
    put s10, 8*\attr, (\attr << 61) | (FRAME >> 2) | RW
    .endr
    sfence.vma
    put s9, 48, 0x123
    put s9, 56, 0x456
    put s9, 64, 0x789
    .irp attr, 0, 1, 2
    sync_alias
    li a0, VA + 4096*\attr + 56
    run load
    emit a2
    li a1, 0x501 + 16*\attr
    run store
    sync_alias
    sample s9, 56
    li a1, 1
    .if \attr
    alias_fault reserve, 5
    alias_fault atomic, 7
    .else
    run reserve
    emit a2
    run atomic
    emit a2
    sync_alias
    sample s9, 56
    .endif
    .endr
    addi a0, s8, 56
    run load
    emit a2
    sync_alias
    li a1, 0xdead
    li a0, VA + 3*4096 + 56
    alias_fault load, 13
    alias_fault store, 15
    li t0, 1 << 62
    csrc menvcfg, t0
    sfence.vma
    .irp attr, 1, 2
    li a0, VA + \attr*4096 + 56
    alias_fault load, 13
    alias_fault store, 15
    .endr
    sample s9, 48
    sample s9, 64

ssnpm:
    # The U leaf is also accessible to S with SUM. S accesses must never
    # ignore the tag. MPRV selects S or U permissions for the same load.
    put s10, 0, (FRAME >> 2) | RW | U
    sfence.vma
    li t0, SUM
    csrs mstatus, t0
    li t0, 1 << 62
    csrs 0x30c, t0               # mstateen0.ENVCFG allows S to program PMM
    .macro pointers pmm
    li a0, \pmm << 32
    run set_pmm
    emit a2
    addi a0, s8, 56
    li a1, 0x700 + \pmm
    run store
    run load
    emit a2
    li a1, 0xdead
    .if \pmm == 3
    li a0, 0xabcd000000000000 | (VA+56)
    .else
    li a0, 0xaa00000000000000 | (VA+56)
    .endif
    run load, 1, 13, a0
    run store, 1, 15, a0
    sample s9, 56
    # A trap from MPRV still records the actual originating mode (M).
    li a4, MPRV
    li t0, 0x800
    csrs mstatus, t0
    la s3, .Ls_return\@
    li s4, 3
    li s5, 13
    mv s6, a0
    la s7, .Ls_load\@
    la t0, trap
    csrw mtvec, t0
    csrs mstatus, a4
.Ls_load\@:
    ld a2, 0(a0)
    j fatal
.Ls_return\@:
    # MRET back into M resets MPP to U.
    .if \pmm
    li a2, -1
    csrs mstatus, a4
    ld a2, 0(a0)
    csrc mstatus, a4
    emit a2
    run load, 0
    emit a2
    li t0, MXR
    csrs mstatus, t0
    run load, 0, 13, a0
    li t0, MXR
    csrc mstatus, t0
    .else
    run load, 0, 13, a0
    .endif
    .if \pmm == 2
    # Bits 56:48 survive a seven-bit mask. A sixteen-bit mask would
    # incorrectly turn this noncanonical address into a valid one.
    li a0, 0xaa5a000000000000 | (VA+56)
    li a3, 0x005a000000000000 | (VA+56)
    run load, 0, 13, a3
    .endif
    .endm
    pointers 0
    pointers 2
    pointers 3

supm:
    # Actual U execution, e64/m1, mask 1101. Page 1 stays invalid. Page
    # 2 faults, then becomes valid. Index order differs from stride order.
    # Change the completed lane's backing word before resumption: restarting
    # at zero would pick up the poison (load) or overwrite it (store).
    li t0, SUM
    csrc mstatus, t0
    li t0, 3 << 32
    csrw senvcfg, t0
    csrr t0, senvcfg
    srli t0, t0, 32
    emit t0
    vsetivli t0, 4, e64, m1, tu, mu
    emit t0
    li t0, 13
    vmv.s.x v0, t0
    la t0, offsets
    vle64.v v4, (t0)
    li a0, 0xabcd000000000000 | (VA+56)
    li a1, 4096
    li a4, VA + 8192 + 56
    li a5, FRAME + 0x5000

    .macro vector_image
    vse64.v v8, (a5)
    .irp pos, 0, 8, 16, 24
    sample a5, \pos
    .endr
    .endm

    .macro physical_image
    mv t1, s9
    .rept 4
    sample t1, 56
    add t1, t1, a1
    .endr
    .endm

    .macro vector_case body, cause, first
    put s10, 0, (FRAME >> 2) | RW | U
    sd zero, 8(s10)
    sd zero, 16(s10)
    put s10, 24, ((FRAME+12288) >> 2) | RW | U
    sfence.vma
    mv t1, s9
    .irp i, 0, 1, 2, 3
    put t1, 56, 0x81 + \i
    add t1, t1, a1
    .endr
    vid.v v8
    li t0, 0x41
    vadd.vx v8, v8, t0

    run \body, 0, \cause, a4
    csrr s0, vstart
    emit s0
    csrw vstart, zero
    vector_image
    physical_image
    li t1, FRAME + 4096*\first
    put t1, 56, 0xbad
    put s10, 16, ((FRAME+8192) >> 2) | RW | U
    sfence.vma a4, zero
    csrw vstart, s0
    run \body, 0
    csrr t0, vstart
    emit t0
    vector_image
    physical_image
    .endm

    vector_case strided_load, 13, 0
    vector_case strided_store, 15, 0
    vector_case indexed_load, 13, 3
    vector_case indexed_store, 15, 3

    sd s11, 0(s11)               # end pointer guards against skipped records
    fence iorw, iorw
    la t0, success
    j uart

set_pmm:
    csrw senvcfg, a0
    csrr a2, senvcfg
    srli a2, a2, 32
set_pmm_done:
    ecall
load:
    ld a2, 0(a0)
load_done:
    ecall
store:
    sd a1, 0(a0)
store_done:
    ecall
reserve:
    lr.d a2, (a0)
reserve_done:
    ecall
atomic:
    amoadd.d a2, a1, (a0)
atomic_done:
    ecall
strided_load:
    vlse64.v v8, (a0), a1, v0.t
strided_load_done:
    ecall
strided_store:
    vsse64.v v8, (a0), a1, v0.t
strided_store_done:
    ecall
indexed_load:
    vloxei64.v v8, (a0), v4, v0.t
indexed_load_done:
    ecall
indexed_store:
    vsoxei64.v v8, (a0), v4, v0.t
indexed_store_done:
    ecall

remap:
    ld a2, 56(s8)
    jalr ra, 128(s8)
    mv a4, a3
    csrr t0, hpmcounter6
    ld t1, 56(s8)
    csrr a6, hpmcounter6
    sub a6, a6, t0
    bne t1, a2, fatal
    sd a1, 0(a0)
    sfence.vma
    csrr t0, hpmcounter6
    ld a5, 56(s8)
    csrr a7, hpmcounter6
    sub a7, a7, t0
    snez a7, a7
    jalr ra, 128(s8)
remap_done:
    ecall

    .macro compare kind, form, addr, asid
\kind\()_\form:
    ld s0, 56(s8)
    ld s1, 56(a4)
    ld s2, 56(a5)
    jalr ra, 128(s8)
    mv t1, a3
    csrw satp, a2
    ld t2, 56(s8)
    csrw satp, a1
    sd a6, 0(s10)
    sd a6, 8(s10)
    sd a7, 16(s10)
    .ifc \kind,inval
    sfence.w.inval
    sinval.vma \addr, \asid
    sfence.inval.ir
    .else
    sfence.vma \addr, \asid
    .endif
    jalr ra, 128(s8)
    ld a6, 56(a5)
    ld a5, 56(a4)
    ld a4, 56(s8)
    csrw satp, a2
    ld a7, 56(s8)
    csrw satp, a1
\kind\()_\form\()_done:
    ecall
    .endm

    .irp kind, fence, inval
    compare \kind, all, zero, zero
    compare \kind, asid, zero, a0
    compare \kind, va, s8, zero
    compare \kind, both, s8, a0
    .endr

    .balign 4
retry:
    csrr t3, mcause
    bne t3, s2, trap
    csrr t3, mstatus
    srli t3, t3, 11
    andi t3, t3, 3
    bne t3, s4, fatal
    csrr t3, mtval
    bne t3, a0, fatal
    csrr t3, mepc
    addi t3, t3, 4
    bne t3, s7, fatal
    bnez s1, fatal
    addi s1, s1, 1
    mret

    .balign 4
trap:
    la t3, fatal
    csrw mtvec, t3
    li t3, MPRV
    csrc mstatus, t3
    csrr t3, mcause
    csrr t4, mtval
    csrr t5, mepc
    csrr t6, mstatus
    srli t6, t6, 11
    andi t6, t6, 3
    bne t3, s5, fatal
    bne t4, s6, fatal
    bne t5, s7, fatal
    bne t6, s4, fatal
    bnez s6, record_fault
    j resume
record_fault:
    emit t3
    emit t4
    emit t6
resume:
    csrw mepc, s3
    li t3, 0x1800
    csrs mstatus, t3
    mret

    .balign 4
fatal:
    li t0, MPRV
    csrc mstatus, t0
    li t0, 0x1f000
    sd s11, 0(t0)
    csrr t1, mepc
    sd t1, 8(t0)
    sd s7, 16(t0)
    csrr t1, mcause
    sd t1, 24(t0)
    sd s5, 32(t0)
    csrr t1, mtval
    sd t1, 40(t0)
    sd s6, 48(t0)
    fence iorw, iorw
    la t0, failure
uart:
    li t1, 0x40000000
1:  lbu t2, 0(t0)
    beqz t2, 2f
    sb t2, 0(t1)
    addi t0, t0, 1
    j 1b
2:  j 2b

    .section .rodata
    .balign 8
offsets:
    .dword 12288, 4096, 8192, 0
success:
    .asciz "<<PASS>>"
failure:
    .asciz "<<FAIL>>"
