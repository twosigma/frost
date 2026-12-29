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

#ifdef __ASSEMBLER__
// clang-format off
// Target environment for the selected, unmodified Sv39 sources. Keep the
// upstream PTE flags, levels, test macros, data and mode transitions. Map
// the test code at its DDR link address so EPCs are directly comparable.
// The suite's SKIP_MEPC and SKIP_MTVAL do not apply to our trap log.
//
// In the three-level permission tests the fixed-width instructions
// place rvtest_data_1 at page offset 0x404. It adds eight to ra on success.
// The superpage alignment, NAPOT and boundary tests use separate pages.
.option norvc
.option norelax
#define RVTEST_ISA(...)
#define RVTEST_CASE(...)
#define REGWIDTH 8
#define SREG sd
#define LI(r, v) li r, v
#define LA(r, v) la r, v
#define Smode 1
#define Umode 0
#define Mmode 3
#define LEVEL0 0
#define LEVEL1 1
#define LEVEL2 2
#define PTE_V 1
#define PTE_R 2
#define PTE_W 4
#define PTE_X 8
#define PTE_U 16
#define PTE_G 32
#define PTE_A 64
#define PTE_D 128
#define MSTATUS_MPRV 0x20000
#define MSTATUS_SUM 0x40000
#define MSTATUS_MXR 0x80000
#define MSTATUS_TVM 0x100000
#define RVTEST_SIGBASE(reg, label) la reg, label
#define RVTEST_SIGUPD(ptr, reg) sd reg, 0(ptr); addi ptr, ptr, 8
#define CANARY .dword 0x0123456789abcdef

// X3 has no PMP. All traps go to M, so no S-mode save area is needed.
#define ALL_MEM_PMP
#define sv_area_sz 0
#define SAVE_AREA_SETUP(...)

.macro RVTEST_CODE_BEGIN
    .globl rvtest_init
rvtest_init:
rvtest_code_begin:
    la s8, trap_log
    la s9, mtrap_sigptr
    la t0, machine_trap
    csrw mtvec, t0
    csrw medeleg, zero
    csrw mstatus, zero
    // The suite treats PBMT encodings as reserved.
    li t0, (1 << 62)
    csrc menvcfg, t0
    li a2, 0
    li ra, 0
.endm

.macro RVTEST_GOTO_LOWER_MODE mode
    li t5, 0x1800
    csrc mstatus, t5
    li t5, (\mode << 11)
    csrs mstatus, t5
    la t5, 1f
    csrw mepc, t5
    mret
1:
.endm

// Every transition back to M also witnesses the preceding privilege level.
#define RVTEST_GOTO_MMODE ecall

// The stock trap buffer is spare because machine_trap uses trap_log.
// Capture the slot and actual value before subsequent setups overwrite it.
// Missing mappings can fault just like malformed leaves.
.macro record_test_pte
    ld t2, 0(t0)
    sd t0, 0(s9)
    sd t2, 8(s9)
    addi s9, s9, 16
.endm

.macro set_pte target, flags, va, level
    .if \level == 2
        la t0, root_pt
    .elseif \level == 1
        la t0, rvtest_slvl2_pg_tbl
    .else
        la t0, rvtest_slvl1_pg_tbl
    .endif
    li t1, (((\va >> (12 + 9 * \level)) & 511) * 8)
    add t0, t0, t1
    la t1, \target
    // A page table pointer always has 4 KiB alignment. The data and code
    // leaves map the enclosing naturally aligned physical superpage.
    .ifnc \target,rvtest_slvl2_pg_tbl
        .ifnc \target,rvtest_slvl1_pg_tbl
#ifdef FROST_MISALIGNED_SUPERPAGE
            // Preserve the test page's raw PPN for both misaligned leaves.
            .ifnc \target,rvtest_data_1
#endif
                srli t1, t1, (12 + 9 * \level)
                slli t1, t1, (12 + 9 * \level)
#ifdef FROST_MISALIGNED_SUPERPAGE
            .endif
#endif
        .endif
    .endif
    srli t1, t1, 2
    // Include the full upper PTE field, including N and PBMT.
    li t2, \flags
    or t1, t1, t2
    sd t1, 0(t0)
    .ifc \target,rvtest_data_1
        record_test_pte
    .endif
    .ifc \target,rvtest_data_1_l0_rw
        record_test_pte
    .endif
    .ifc \target,rvtest_data_1_l0_x
        record_test_pte
    .endif
    .ifc \target,rvtest_code_begin
        la t0, root_pt
        sd t1, 16(t0)
    .endif
.endm
#define PTE_SETUP_RV39_New(pa, flags, va, level) set_pte pa, flags, va, level
#define SATP_SETUP_RV64(mode) enable_sv39
.macro enable_sv39
    la t0, root_pt
    srli t0, t0, 12
    li t1, (8 << 60)
    or t0, t0, t1
    csrw satp, t0
.endm

.macro RVTEST_CODE_END
    j finished
machine_trap:
    csrr t3, mcause
    csrr t4, mepc
    csrr t5, mtval
    sd t3, 0(s8)
    sd t4, 8(s8)
    sd t5, 16(s8)
    sd ra, 24(s8)
    addi s8, s8, 32
    li t6, 12
    beq t3, t6, fetch_fault
    addi t4, t4, 4
    addi t6, t3, -8
    sltiu t6, t6, 4
    beqz t6, resume
    li t6, 0x20000
    csrc mstatus, t6
    li t6, 0x1800
    csrs mstatus, t6
    j resume
fetch_fault:
    mv t4, x4
resume:
    csrw mepc, t4
    mret
finished:
    csrw satp, zero
    sfence.vma
.endm

#define RVTEST_DATA_BEGIN .data; .balign 4096; rvtest_data_begin: root_pt: .zero 4096
#define RVTEST_PTE_IDENT_MAP(...) .zero 4096
#define RVTEST_DATA_END
// Room for the largest selection (15 cases x 4 traps). Keep the original
// signature bounds and canaries intact. Check both unused log tails.
#undef RVMODEL_DATA_END
#define RVMODEL_DATA_END .balign 16; trap_log: .zero 2048; .global end_signature; end_signature:

// clang-format on
#endif
