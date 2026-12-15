// FROST startup for riscv-arch-test, ddr and icache configs
//
// The pinned arch_test.h never invokes RVMODEL_BOOT, so this stub does the
// startup work. _start lives in .init, the only code in the low BRAM ROM; the
// test code runs from the cached DDR region. Every section loads in place
// (LMA == VMA), so there is no data copy: the stub zeroes .sbss/.bss and
// far-jumps to the framework's rvtest_init entry point, which is beyond JAL
// range, hence the register jump.
//
// Under lp64 the DDR-resident symbols sit ~2 GiB above this stub, beyond
// both PCREL_HI20 reach (la) and medlow's absolute lui range, so the stub
// takes their absolute addresses from a local literal pool (R_RISCV_64
// relocations always resolve).

    .section .init
    .globl _start
_start:
    // Zero .sbss
    la   t2, 9f
    ld   t0, 0(t2)          // __sbss_start
    ld   t1, 8(t2)          // __sbss_end
1:  beq  t0, t1, 2f
    sw   zero, 0(t0)
    addi t0, t0, 4
    j    1b

    // Zero .bss
2:  ld   t0, 16(t2)         // __bss_start
    ld   t1, 24(t2)         // __bss_end
3:  beq  t0, t1, 4f
    sw   zero, 0(t0)
    addi t0, t0, 4
    j    3b

    // RVTEST_INIT_GPRS leaves x14 untouched unless instruction counting is
    // enabled. Hints signatures require the Spike reference's initial zero;
    // establish it explicitly rather than depending on reset GPR contents.
4:  li   a4, 0
#ifdef FROST_COUNT_ZVK
    // The masked ACT macros clear vd with vxor.vv vd,vd,vd. Before the
    // first write, randomized VRF read-port copies can disagree. Establish
    // Spike's zero initial contents in every byte, including mask bits.
    li   t1, 0x600
    csrs mstatus, t1
    vsetvli t0, zero, e8, m8, ta, ma
    vmv.v.i v0, 0
    vmv.v.i v8, 0
    vmv.v.i v16, 0
    vmv.v.i v24, 0
    // The retire trace records the ALU result, whereas the CSR instruction
    // itself retires before its value reaches the integer register file.
    csrr t0, vlenb
frost_zvk_vlen:
    slli t0, t0, 3
    csrc mstatus, t1
#endif
    // Far jump to the DDR-resident framework entry point
    ld   t0, 32(t2)         // rvtest_init
    jr   t0

    .balign 8
9:  .dword __sbss_start
    .dword __sbss_end
    .dword __bss_start
    .dword __bss_end
    .dword rvtest_init
