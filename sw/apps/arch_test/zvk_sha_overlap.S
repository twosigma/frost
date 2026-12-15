// Exercise the original inst_8 register conflicts independently of the
// corrected ACT inputs. At VLEN 128 only the e32 groups fit at LMUL 1.
// A missing trap leaves a zero record. The host checks every field.
#include "model_test.h"

    .macro overlap op, sew
    la      a1, 1f
    vsetivli zero, 4, \sew, m1, ta, ma
1:  \op     v16, v17, v16
    addi    a0, a0, 16
    .endm

    .section .text.init
    .globl rvtest_entry_point, rvtest_init
rvtest_entry_point:
rvtest_init:
    li      t0, 0x600
    csrs    mstatus, t0
    la      a0, begin_signature
    la      t0, trap
    csrw    mtvec, t0
    overlap vsha2ch.vv, e32
    overlap vsha2cl.vv, e32
#if __riscv_v_min_vlen >= 256
    overlap vsha2ch.vv, e64
    overlap vsha2cl.vv, e64
    overlap vsha2ms.vv, e64
#endif
    RVMODEL_HALT

    .balign 4
trap:
    csrr    t0, mcause
    sw      t0, 0(a0)
    csrr    t0, mepc
    sub     t0, t0, a1
    sw      t0, 4(a0)
    csrr    t0, mtval
    sw      t0, 8(a0)
    csrr    t0, vtype
    slli    t0, t0, 8
    csrr    t1, vl
    or      t0, t0, t1
    sw      t0, 12(a0)
    addi    t0, a1, 4
    csrw    mepc, t0
    mret

    .data
    RVMODEL_DATA_BEGIN
    .zero 2 * 16
#if __riscv_v_min_vlen >= 256
    .zero 3 * 16
#endif
    RVMODEL_DATA_END
