# Directed TestRIG gap trace 1: PTE store followed by translated load.
# Covers ordered leaf, global-leaf, 2 MiB superpage-leaf, and non-leaf PTE
# updates (SFENCE.VMA all four operand forms, full Svinval sequence across
# both shared-root ASIDs, delayed-data PTE stores, valid-to-invalid and
# permission downgrades, and Svvptc invalid-to-valid via mret) as well as
# unordered valid-to-valid PTE updates (no fence, partial sfence.w.inval,
# single-ASID invalidation on a shared root, and ASID-only invalidation on
# a global leaf) where FROST may legally use the old translation: unordered
# loads target x0 at the differing offset (+0) and a live register at a
# common-sentinel offset (+8), then order and compare strictly.
# Retains the whole stateful setup under .noshrink per svinval rules.
.noshrink
# Setup constants, shared Sv39 tables in DDR, and backing pages
.4byte 0x10000093 # addi x1, x0, 256
.4byte 0x00300113 # addi x2, x0, 3
.4byte 0x000021b7 # lui x3, 0x2
.4byte 0x8001819b # addiw x3, x3, -2048
.4byte 0x00001237 # lui x4, 0x1
.4byte 0x8002021b # addiw x4, x4, -2048
.4byte 0x800122b7 # lui x5, 0x80012
.4byte 0x02029293 # slli x5, x5, 32
.4byte 0x0202d293 # srli x5, x5, 32
.4byte 0x80011337 # lui x6, 0x80011
.4byte 0x02031313 # slli x6, x6, 32
.4byte 0x02035313 # srli x6, x6, 32
.4byte 0x200013b7 # lui x7, 0x20001
.4byte 0xcc73839b # addiw x7, x7, -825
.4byte 0x20001437 # lui x8, 0x20001
.4byte 0x0c74041b # addiw x8, x8, 199
.4byte 0x200014b7 # lui x9, 0x20001
.4byte 0x4c74849b # addiw x9, x9, 1223
.4byte 0x80003537 # lui x10, 0x80003
.4byte 0x02051513 # slli x10, x10, 32
.4byte 0x02055513 # srli x10, x10, 32
.4byte 0x802005b7 # lui x11, 0x80200
.4byte 0x02059593 # slli x11, x11, 32
.4byte 0x0205d593 # srli x11, x11, 32
.4byte 0x80001637 # lui x12, 0x80001
.4byte 0x02061613 # slli x12, x12, 32
.4byte 0x00080fb7 # lui x31, 0x80
.4byte 0x010f8f9b # addiw x31, x31, 16
.4byte 0x01f66633 # or x12, x12, x31
.4byte 0x800026b7 # lui x13, 0x80002
.4byte 0x02069693 # slli x13, x13, 32
.4byte 0x00080fb7 # lui x31, 0x80
.4byte 0x010f8f9b # addiw x31, x31, 16
.4byte 0x01f6e6b3 # or x13, x13, x31
.4byte 0x00100713 # addi x14, x0, 1
.4byte 0x00200793 # addi x15, x0, 2
.4byte 0x80010837 # lui x16, 0x80010
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x0cf00893 # addi x17, x0, 207
.4byte 0x01183023 # sd x17, 0(x16) (root[0]: low BRAM S-mode gigapage)
.4byte 0x200048b7 # lui x17, 0x20004
.4byte 0x4018889b # addiw x17, x17, 1025
.4byte 0x01183823 # sd x17, 16(x16) (root[2] -> l1)
.4byte 0x200058b7 # lui x17, 0x20005
.4byte 0x8018889b # addiw x17, x17, -2047
.4byte 0x01133023 # sd x17, 0(x6) (l1[0] -> l0_a)
.4byte 0x200058b7 # lui x17, 0x20005
.4byte 0xc018889b # addiw x17, x17, -1023
.4byte 0x01133423 # sd x17, 8(x6) (l1[1] -> l0_b)
.4byte 0x200808b7 # lui x17, 0x20080
.4byte 0x0c78889b # addiw x17, x17, 199
.4byte 0x01133823 # sd x17, 16(x6) (l1[2]: 2 MiB leaf VA_MEGA -> PA_MEGA_A)
.4byte 0x0072bc23 # sd x7, 24(x5) (l0_a[3]: VA1 -> PA_A)
.4byte 0x200018b7 # lui x17, 0x20001
.4byte 0xce78889b # addiw x17, x17, -793
.4byte 0x0312b023 # sd x17, 32(x5) (l0_a[4]: VA_G -> PA_A (global))
.4byte 0x200048b7 # lui x17, 0x20004
.4byte 0x4c78889b # addiw x17, x17, 1223
.4byte 0x0912b423 # sd x17, 136(x5) (l0_a[0x11]: map l1 itself)
.4byte 0x200058b7 # lui x17, 0x20005
.4byte 0x8c78889b # addiw x17, x17, -1849
.4byte 0x0912b823 # sd x17, 144(x5) (l0_a[0x12]: map l0_a itself)
.4byte 0x80013837 # lui x16, 0x80013
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x00783023 # sd x7, 0(x16) (l0_b[0]: VA2 -> PA_A)
.4byte 0x80014837 # lui x16, 0x80014
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x00983023 # sd x9, 0(x16) (l0_c[0]: VA2 -> PA_C)
.4byte 0x55556937 # lui x18, 0x55556
.4byte 0x6669091b # addiw x18, x18, 1638
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x77779fb7 # lui x31, 0x77779
.4byte 0x888f8f9b # addiw x31, x31, -1912
.4byte 0x01f96933 # or x18, x18, x31
.4byte 0x80003837 # lui x16, 0x80003
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x111128b7 # lui x17, 0x11112
.4byte 0x2228889b # addiw x17, x17, 546
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x33334fb7 # lui x31, 0x33334
.4byte 0x444f8f9b # addiw x31, x31, 1092
.4byte 0x01f8e8b3 # or x17, x17, x31
.4byte 0x01183023 # sd x17, 0(x16) (PA_A+0)
.4byte 0x01283423 # sd x18, 8(x16) (PA_A+8 = V_COMMON)
.4byte 0x80004837 # lui x16, 0x80004
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0xaaaac8b7 # lui x17, 0xaaaac
.4byte 0xbbb8889b # addiw x17, x17, -1093
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0xccccefb7 # lui x31, 0xcccce
.4byte 0xdddf8f9b # addiw x31, x31, -547
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01f8e8b3 # or x17, x17, x31
.4byte 0x01183023 # sd x17, 0(x16) (PA_B+0)
.4byte 0x01283423 # sd x18, 8(x16) (PA_B+8 = V_COMMON)
.4byte 0x80005837 # lui x16, 0x80005
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x135728b7 # lui x17, 0x13572
.4byte 0x4688889b # addiw x17, x17, 1128
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x9acecfb7 # lui x31, 0x9acec
.4byte 0xdf0f8f9b # addiw x31, x31, -528
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01f8e8b3 # or x17, x17, x31
.4byte 0x01183023 # sd x17, 0(x16) (PA_C+0)
.4byte 0x01283423 # sd x18, 8(x16) (PA_C+8 = V_COMMON)
.4byte 0x80200837 # lui x16, 0x80200
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x246818b7 # lui x17, 0x24681
.4byte 0x3578889b # addiw x17, x17, 855
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0xace0cfb7 # lui x31, 0xace0c
.4byte 0xdf1f8f9b # addiw x31, x31, -527
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01f8e8b3 # or x17, x17, x31
.4byte 0x01183023 # sd x17, 0(x16) (PA_MEGA_A+0)
.4byte 0x01283423 # sd x18, 8(x16) (PA_MEGA_A+8 = V_COMMON)
.4byte 0x80400837 # lui x16, 0x80400
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0xf0e1d8b7 # lui x17, 0xf0e1d
.4byte 0x2c38889b # addiw x17, x17, 707
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0xb4a59fb7 # lui x31, 0xb4a59
.4byte 0x687f8f9b # addiw x31, x31, 1671
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01f8e8b3 # or x17, x17, x31
.4byte 0x01183023 # sd x17, 0(x16) (PA_MEGA_B+0)
.4byte 0x01283423 # sd x18, 8(x16) (PA_MEGA_B+8 = V_COMMON)
.4byte 0x30509073 # csrw mtvec, x1
.4byte 0x30201073 # csrw medeleg, x0
.4byte 0x18061073 # csrw satp, x12
.4byte 0x12000073 # sfence.vma x0, x0 (order initial tables)
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
# 1a. Ordered leaf remap PA_A -> PA_B with selective SFENCE.VMA (va, asid) for both ASIDs
.4byte 0x00053a03 # ld x20, 0(x10) (warm ASID 1: D_A)
.4byte 0x18069073 # csrw satp, x13
.4byte 0x00053a83 # ld x21, 0(x10) (warm ASID 2: D_A)
.4byte 0x0082bc23 # sd x8, 24(x5) (PTE store: l0_a[3] <- PA_B)
.4byte 0x12f50073 # sfence.vma x10, x15 (va, asid 2)
.4byte 0x12e50073 # sfence.vma x10, x14 (va, asid 1)
.4byte 0x00053b03 # ld x22, 0(x10) (ordered ASID 2: must be D_B)
.4byte 0x18061073 # csrw satp, x12
.4byte 0x00053b83 # ld x23, 0(x10) (ordered ASID 1: must be D_B)
# 1b. Delayed-data PTE store PA_B -> PA_C with SFENCE.VMA (va, x0)
.4byte 0x000489b3 # add x19, x9, x0
.4byte 0x00200f93 # addi x31, x0, 2 (delay chain: load Q5 = floor((2^64-1)/243) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x0dbf8f93 # addi x31, x31, 219
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x105f8f93 # addi x31, x31, 261
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x223f8f93 # addi x31, x31, 547
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x68df8f93 # addi x31, x31, 1677
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x159f8f93 # addi x31, x31, 345
.4byte 0x01f9c9b3 # xor x19, x19, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01f9c9b3 # xor x19, x19, x31 (restore original value after five dependent divides by 3)
.4byte 0x0132bc23 # sd x19, 24(x5) (delayed PTE store: l0_a[3] <- PA_C)
.4byte 0x12050073 # sfence.vma x10, x0 (va, all ASIDs)
.4byte 0x00053c03 # ld x24, 0(x10) (ordered ASID 1: must be D_C)
.4byte 0x18069073 # csrw satp, x13
.4byte 0x00053c83 # ld x25, 0(x10) (ordered ASID 2: must be D_C)
# 1c. Ordered leaf remap PA_C -> PA_A with SFENCE.VMA (x0, asid) for both ASIDs
.4byte 0x0072bc23 # sd x7, 24(x5) (PTE store: l0_a[3] <- PA_A)
.4byte 0x12f00073 # sfence.vma x0, x15 (all VAs, asid 2)
.4byte 0x12e00073 # sfence.vma x0, x14 (all VAs, asid 1)
.4byte 0x00053d03 # ld x26, 0(x10) (ordered ASID 2: must be D_A)
.4byte 0x18061073 # csrw satp, x12
.4byte 0x00053d83 # ld x27, 0(x10) (ordered ASID 1: must be D_A)
# 2a. Ordered leaf remap PA_A -> PA_B with full Svinval (va, asid) for both ASIDs
.4byte 0x18069073 # csrw satp, x13
.4byte 0x00053a03 # ld x20, 0(x10) (warm ASID 2: D_A)
.4byte 0x0082bc23 # sd x8, 24(x5) (PTE store: l0_a[3] <- PA_B)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e50073 # sinval.vma x10, x14 (va, asid 1)
.4byte 0x16f50073 # sinval.vma x10, x15 (va, asid 2)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053a83 # ld x21, 0(x10) (ordered ASID 2: must be D_B)
.4byte 0x18061073 # csrw satp, x12
.4byte 0x00053b03 # ld x22, 0(x10) (ordered ASID 1: must be D_B)
# 2b. Delayed-data PTE store PA_B -> PA_C with full Svinval (va, x0)
.4byte 0x000489b3 # add x19, x9, x0
.4byte 0x00200f93 # addi x31, x0, 2 (delay chain: load Q5 = floor((2^64-1)/243) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x0dbf8f93 # addi x31, x31, 219
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x105f8f93 # addi x31, x31, 261
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x223f8f93 # addi x31, x31, 547
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x68df8f93 # addi x31, x31, 1677
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x159f8f93 # addi x31, x31, 345
.4byte 0x01f9c9b3 # xor x19, x19, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01f9c9b3 # xor x19, x19, x31 (restore original value after five dependent divides by 3)
.4byte 0x0132bc23 # sd x19, 24(x5) (delayed PTE store: l0_a[3] <- PA_C)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16050073 # sinval.vma x10, x0 (va, all ASIDs)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053b83 # ld x23, 0(x10) (ordered ASID 1: must be D_C)
# 2c. Ordered leaf remap PA_C -> PA_A with full Svinval (x0, x0)
.4byte 0x0072bc23 # sd x7, 24(x5) (PTE store: l0_a[3] <- PA_A)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16000073 # sinval.vma x0, x0 (all VAs, all ASIDs)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053c03 # ld x24, 0(x10) (ordered ASID 1: must be D_A)
# 3a. Ordered non-leaf L1 pointer update l0_b -> l0_c with full Svinval (x0, asid)
.4byte 0x0005ba03 # ld x20, 0(x11) (warm VA2 via l0_b: D_A)
.4byte 0x20005937 # lui x18, 0x20005
.4byte 0x0019091b # addiw x18, x18, 1
.4byte 0x01233423 # sd x18, 8(x6) (PTE store: l1[1] <- l0_c)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e00073 # sinval.vma x0, x14 (walk cache + leaf, asid 1)
.4byte 0x16f00073 # sinval.vma x0, x15 (walk cache + leaf, asid 2)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x0005ba83 # ld x21, 0(x11) (ordered VA2 via l0_c: must be D_C)
.4byte 0x20005937 # lui x18, 0x20005
.4byte 0xc019091b # addiw x18, x18, -1023
.4byte 0x01233423 # sd x18, 8(x6) (restore l1[1] <- l0_b)
.4byte 0x12000073 # sfence.vma x0, x0 (order restored non-leaf)
.4byte 0x0005bb03 # ld x22, 0(x11) (ordered VA2 via l0_b: must be D_A)
# 3b. Ordered 2 MiB superpage leaf remap PA_MEGA_A -> PA_MEGA_B (full Svinval & SFENCE.VMA)
.4byte 0x80400837 # lui x16, 0x80400
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x00083a03 # ld x20, 0(x16) (warm 2 MiB superpage: D_MA)
.4byte 0x20100937 # lui x18, 0x20100
.4byte 0x0c79091b # addiw x18, x18, 199
.4byte 0x01233823 # sd x18, 16(x6) (PTE store: l1[2] <- PA_MEGA_B)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e80073 # sinval.vma x16, x14 (superpage va, asid 1)
.4byte 0x16f80073 # sinval.vma x16, x15 (superpage va, asid 2)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00083a83 # ld x21, 0(x16) (ordered 2 MiB load: must be D_MB)
.4byte 0x20080937 # lui x18, 0x20080
.4byte 0x0c79091b # addiw x18, x18, 199
.4byte 0x01233823 # sd x18, 16(x6) (restore l1[2] <- PA_MEGA_A)
.4byte 0x12080073 # sfence.vma x16, x0 (superpage va, all ASIDs)
.4byte 0x00083b03 # ld x22, 0(x16) (ordered 2 MiB load: must be D_MA)
# 4a. Ordered valid->invalid leaf + Svvptc invalid->valid via mret (no sfence)
.4byte 0x00053a03 # ld x20, 0(x10) (warm VA1: D_A)
.4byte 0x0002bc23 # sd x0, 24(x5) (PTE store: clear l0_a[3] V bit)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e50073 # sinval.vma x10, x14 (va, asid 1)
.4byte 0x16f50073 # sinval.vma x10, x15 (va, asid 2)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053a83 # ld x21, 0(x10) (must raise load page fault (13))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
# Svvptc: install valid PA_C leaf in M-mode without sfence.vma, drain via mret
.4byte 0x0092bc23 # sd x9, 24(x5) (PTE store: l0_a[3] <- PA_C (V=0 -> V=1))
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
.4byte 0x00053c03 # ld x24, 0(x10) (Svvptc load after mret without sfence: must be D_C)
# 4b. Ordered R/W -> R-only permission downgrade with SFENCE.VMA
.4byte 0x20001937 # lui x18, 0x20001
.4byte 0xcc39091b # addiw x18, x18, -829
.4byte 0x0122bc23 # sd x18, 24(x5) (PTE store: l0_a[3] <- PA_A (R-only))
.4byte 0x12050073 # sfence.vma x10, x0 (va, all ASIDs)
.4byte 0x00053c83 # ld x25, 0(x10) (R-only load succeeds: D_A)
.4byte 0x01953023 # sd x25, 0(x10) (R-only store must raise store page fault (15))
.4byte 0x34202d73 # csrr x26, mcause
.4byte 0x34302df3 # csrr x27, mtval
.4byte 0x0072bc23 # sd x7, 24(x5) (restore l0_a[3] <- PA_A (R/W))
.4byte 0x12000073 # sfence.vma x0, x0 (order restored R/W leaf)
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
# 5a. Unordered leaf remap PA_A -> PA_B with NO fence at all
.4byte 0x00053a03 # ld x20, 0(x10) (warm TLB in ASID 1: D_A)
.4byte 0x0082bc23 # sd x8, 24(x5) (unordered PTE store: l0_a[3] <- PA_B (no fence))
.4byte 0x00053003 # ld x0, 0(x10) (unordered translated load +0 -> x0 (old PA_A or new PA_B both legal))
.4byte 0x00853a83 # ld x21, 8(x10) (unordered translated load +8 -> x21 (must be V_COMMON on either page))
.4byte 0x12050073 # sfence.vma x10, x0 (now order PA_B for both ASIDs)
.4byte 0x00053b03 # ld x22, 0(x10) (ordered load after fence: must be D_B)
# 5b. Unordered leaf remap PA_B -> PA_A with delayed PTE store and only sfence.w.inval
.4byte 0x000389b3 # add x19, x7, x0
.4byte 0x00200f93 # addi x31, x0, 2 (delay chain: load Q5 = floor((2^64-1)/243) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x0dbf8f93 # addi x31, x31, 219
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x105f8f93 # addi x31, x31, 261
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x223f8f93 # addi x31, x31, 547
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x68df8f93 # addi x31, x31, 1677
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x159f8f93 # addi x31, x31, 345
.4byte 0x01f9c9b3 # xor x19, x19, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01f9c9b3 # xor x19, x19, x31 (restore original value after five dependent divides by 3)
.4byte 0x0132bc23 # sd x19, 24(x5) (unordered delayed PTE store: l0_a[3] <- PA_A)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x00053003 # ld x0, 0(x10) (unordered load +0 -> x0 (incomplete Svinval: old PA_B or new PA_A legal))
.4byte 0x00853b83 # ld x23, 8(x10) (unordered load +8 -> x23 (must be V_COMMON))
.4byte 0x16e50073 # sinval.vma x10, x14 (complete Svinval: asid 1)
.4byte 0x16f50073 # sinval.vma x10, x15 (complete Svinval: asid 2)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053c03 # ld x24, 0(x10) (ordered load after completing Svinval: must be D_A)
# 5c. Unordered shared-root case: invalidate only ASID 2, access ASID 1 unordered, then invalidate ASID 1
.4byte 0x00053a03 # ld x20, 0(x10) (warm ASID 1: D_A)
.4byte 0x18069073 # csrw satp, x13
.4byte 0x00053a83 # ld x21, 0(x10) (warm ASID 2: D_A)
.4byte 0x0082bc23 # sd x8, 24(x5) (PTE store: l0_a[3] <- PA_B)
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16f50073 # sinval.vma x10, x15 (invalidate ONLY ASID 2)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053c83 # ld x25, 0(x10) (ordered ASID 2: must be D_B)
.4byte 0x18061073 # csrw satp, x12
.4byte 0x00053003 # ld x0, 0(x10) (unordered ASID 1 load +0 -> x0 (stale PA_A or new PA_B both legal))
.4byte 0x00853d03 # ld x26, 8(x10) (unordered ASID 1 load +8 -> x26 (must be V_COMMON))
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e50073 # sinval.vma x10, x14 (now invalidate ASID 1)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053d83 # ld x27, 0(x10) (ordered ASID 1 after fence: must be D_B)
# 5d. Global leaf (G=1): ASID-only sfence.vma is unordered; VA+x0 Svinval/SFENCE.VMA orders it
.4byte 0x80004837 # lui x16, 0x80004
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x00083a03 # ld x20, 0(x16) (warm global leaf VA_G: D_A)
.4byte 0x20001937 # lui x18, 0x20001
.4byte 0x0e79091b # addiw x18, x18, 231
.4byte 0x0322b023 # sd x18, 32(x5) (PTE store: l0_a[4] <- PA_B (global))
.4byte 0x12e00073 # sfence.vma x0, x14 (ASID-only sfence.vma does NOT order global leaf)
.4byte 0x00083003 # ld x0, 0(x16) (unordered global load +0 -> x0 (stale PA_A or new PA_B both legal))
.4byte 0x00883e03 # ld x28, 8(x16) (unordered global load +8 -> x28 (must be V_COMMON))
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16080073 # sinval.vma x16, x0 (rs2=x0 orders global leaf)
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00083e83 # ld x29, 0(x16) (ordered global load after rs2=x0 Svinval: must be D_B)
