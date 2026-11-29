# A valid-to-invalid leaf update must fault after either ordering sequence.
# Warm the old translation first; retain the complete setup during shrinking.
.noshrink
.4byte 0x10000093 # addi x1, x0, 256
.4byte 0x00002237 # lui x4, 0x2
.4byte 0x8002021b # addiw x4, x4, -2048
.4byte 0x000012b7 # lui x5, 0x1
.4byte 0x8002829b # addiw x5, x5, -2048
.4byte 0x80003537 # lui x10, 0x80003
.4byte 0x02051513 # slli x10, x10, 32
.4byte 0x02055513 # srli x10, x10, 32
.4byte 0x800125b7 # lui x11, 0x80012
.4byte 0x02059593 # slli x11, x11, 32
.4byte 0x0205d593 # srli x11, x11, 32
.4byte 0x80001637 # lui x12, 0x80001
.4byte 0x02061613 # slli x12, x12, 32
.4byte 0x000803b7 # lui x7, 0x80
.4byte 0x0103839b # addiw x7, x7, 16
.4byte 0x00766633 # or x12, x12, x7
.4byte 0x00100713 # addi x14, x0, 1
.4byte 0x80010837 # lui x16, 0x80010
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x0cf00893 # addi x17, x0, 207
.4byte 0x01183023 # root[0]: low BRAM S-mode gigapage
.4byte 0x200048b7 # lui x17, 0x20004
.4byte 0x4018889b # addiw x17, x17, 1025
.4byte 0x01183823 # root[2] -> l1
.4byte 0x80011837 # lui x16, 0x80011
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x200058b7 # lui x17, 0x20005
.4byte 0x8018889b # addiw x17, x17, -2047
.4byte 0x01183023 # l1[0] -> l0
.4byte 0x200058b7 # lui x17, 0x20005
.4byte 0x8c78889b # addiw x17, x17, -1849
.4byte 0x0915b823 # map l0 table itself
.4byte 0x200018b7 # lui x17, 0x20001
.4byte 0xcc78889b # addiw x17, x17, -825
.4byte 0x0115bc23 # l0[3]: VA -> PA 0x80003000
.4byte 0x43c7b937 # lui x18, 0x43c7b
.4byte 0xe6d9091b # addiw x18, x18, -403
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0xf52373b7 # lui x7, 0xf5237
.4byte 0x4af3839b # addiw x7, x7, 1199
.4byte 0x02039393 # slli x7, x7, 32
.4byte 0x0203d393 # srli x7, x7, 32
.4byte 0x00796933 # or x18, x18, x7
.4byte 0x01253023 # old page data
.4byte 0x30509073 # csrw mtvec, x1
.4byte 0x30201073 # csrw medeleg, x0
.4byte 0x18061073 # Sv39 ASID 1
.4byte 0x12000073 # order initial page tables
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x3002a073 # csrs mstatus, MPP_S
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret -> S
.4byte 0x00053a03 # warm translation
.4byte 0x0005bc23 # clear leaf V bit
.4byte 0x18000073 # sfence.w.inval
.4byte 0x16e50073 # sinval.vma x10, x14
.4byte 0x18100073 # sfence.inval.ir
.4byte 0x00053a83 # must raise load page fault, not return old data
.4byte 0x34202b73 # mcause must be 13
.4byte 0x34302bf3 # mtval must be 0x80003000
.4byte 0x0115bc23 # restore valid leaf in M-mode
.4byte 0x12000073 # order restored leaf
.4byte 0x30023073 # csrc mstatus, MPP
.4byte 0x3002a073 # csrs mstatus, MPP_S
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret -> S
.4byte 0x00053a03 # warm translation
.4byte 0x0005bc23 # clear leaf V bit
.4byte 0x12e50073 # sfence.vma x10, x14
.4byte 0x00053a83 # must raise load page fault, not return old data
.4byte 0x34202b73 # mcause must be 13
.4byte 0x34302bf3 # mtval must be 0x80003000
