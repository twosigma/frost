# Directed TestRIG gap trace 4: Cache-block operations (cbo.clean, cbo.flush,
# cbo.inval, cbo.zero) issued immediately on lines with pending stores.
# Exercises SQ drain ordering across both 32-byte sectors, deep pending-store
# bursts, back-to-back CMOs, delayed-data stores, younger stores/loads behind
# the CBO, Sv39 R-only / D=0 / NC / IO aliases, S-mode & U-mode CBIE=01
# (flush-on-inval) vs CBIE=11 (deterministic post-state), CBIE=00 trap
# preservation, low-BRAM cbo.inval, and device-window / unmapped cbo.zero faults.
# Note on cbo.zero: Sail 0.16's RVFI-DII recorder enforces a 16-byte write
# limit (core/rvfi_dii.sail:214) and aborts on any retiring 64-byte cbo.zero.
# This trace covers Sail-comparable faulting cbo.zero paths: same-line
# pending cached-DDR stores (RO alias, D=0 alias, M-mode MPRV=S, S/U
# CBZE=0), a precise device-window store, and an unmapped-PA cbo.zero
# following a pending cached-DDR store, verifying every prior store
# survives intact after each trap; retiring 64-byte cbo.zero with pending
# stores is checked by the cbo_zero_test cocotb benches.
.noshrink
# Setup constants, Sv39 page tables, and neighbor sentinels
.4byte 0x10000093 # addi x1, x0, 256
.4byte 0x00300113 # addi x2, x0, 3
.4byte 0x000021b7 # lui x3, 0x2
.4byte 0x8001819b # addiw x3, x3, -2048
.4byte 0x00001237 # lui x4, 0x1
.4byte 0x8002021b # addiw x4, x4, -2048
.4byte 0x800062b7 # lui x5, 0x80006
.4byte 0x02029293 # slli x5, x5, 32
.4byte 0x0202d293 # srli x5, x5, 32
.4byte 0x80000337 # lui x6, 0x80000
.4byte 0x02031313 # slli x6, x6, 32
.4byte 0x02035313 # srli x6, x6, 32
.4byte 0x800013b7 # lui x7, 0x80001
.4byte 0x02039393 # slli x7, x7, 32
.4byte 0x0203d393 # srli x7, x7, 32
.4byte 0x80002437 # lui x8, 0x80002
.4byte 0x02041413 # slli x8, x8, 32
.4byte 0x02045413 # srli x8, x8, 32
.4byte 0x800034b7 # lui x9, 0x80003
.4byte 0x02049493 # slli x9, x9, 32
.4byte 0x0204d493 # srli x9, x9, 32
.4byte 0x80004537 # lui x10, 0x80004
.4byte 0x02051513 # slli x10, x10, 32
.4byte 0x02055513 # srli x10, x10, 32
.4byte 0x800055b7 # lui x11, 0x80005
.4byte 0x02059593 # slli x11, x11, 32
.4byte 0x0205d593 # srli x11, x11, 32
.4byte 0x80008637 # lui x12, 0x80008
.4byte 0x02061613 # slli x12, x12, 32
.4byte 0x02065613 # srli x12, x12, 32
.4byte 0x000066b7 # lui x13, 0x6
.4byte 0x40000737 # lui x14, 0x40000
.4byte 0x0407071b # addiw x14, x14, 64
.4byte 0x800107b7 # lui x15, 0x80010
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0207d793 # srli x15, x15, 32
.4byte 0x0cf00813 # addi x16, x0, 207
.4byte 0x0107b023 # sd x16, 0(x15) (root[0]: low BRAM S-mode gigapage)
.4byte 0x20004837 # lui x16, 0x20004
.4byte 0x4018081b # addiw x16, x16, 1025
.4byte 0x0107b823 # sd x16, 16(x15) (root[2] -> l1)
.4byte 0x800117b7 # lui x15, 0x80011
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0207d793 # srli x15, x15, 32
.4byte 0x20005837 # lui x16, 0x20005
.4byte 0x8018081b # addiw x16, x16, -2047
.4byte 0x0107b023 # sd x16, 0(x15) (l1[0] -> l0)
.4byte 0x800127b7 # lui x15, 0x80012
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0207d793 # srli x15, x15, 32
.4byte 0x20002837 # lui x16, 0x20002
.4byte 0x8c78081b # addiw x16, x16, -1849
.4byte 0x0107b023 # sd x16, 0(x15) (l0[0]: VA_RW)
.4byte 0x20002837 # lui x16, 0x20002
.4byte 0x8438081b # addiw x16, x16, -1981
.4byte 0x0107b423 # sd x16, 8(x15) (l0[1]: VA_RO (W=0, D=0))
.4byte 0x20002837 # lui x16, 0x20002
.4byte 0x8478081b # addiw x16, x16, -1977
.4byte 0x0107b823 # sd x16, 16(x15) (l0[2]: VA_CLEAN (R/W, D=0))
.4byte 0x20000837 # lui x16, 0x20000
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x20002fb7 # lui x31, 0x20002
.4byte 0x8c7f8f9b # addiw x31, x31, -1849
.4byte 0x01f86833 # or x16, x16, x31
.4byte 0x0107bc23 # sd x16, 24(x15) (l0[3]: VA_NC)
.4byte 0x40000837 # lui x16, 0x40000
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x20002fb7 # lui x31, 0x20002
.4byte 0x8c7f8f9b # addiw x31, x31, -1849
.4byte 0x01f86833 # or x16, x16, x31
.4byte 0x0307b023 # sd x16, 32(x15) (l0[4]: VA_IO)
.4byte 0x20002837 # lui x16, 0x20002
.4byte 0x8d78081b # addiw x16, x16, -1833
.4byte 0x0307b423 # sd x16, 40(x15) (l0[5]: VA_U_RW)
.4byte 0x20002837 # lui x16, 0x20002
.4byte 0x0db8081b # addiw x16, x16, 219
.4byte 0x0507b023 # sd x16, 64(x15) (l0[8]: VA_UCODE)
.4byte 0xaaaa58b7 # lui x17, 0xaaaa5
.4byte 0x5558889b # addiw x17, x17, 1365
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x11112fb7 # lui x31, 0x11112
.4byte 0x222f8f9b # addiw x31, x31, 546
.4byte 0x01f8e8b3 # or x17, x17, x31
.4byte 0x33334937 # lui x18, 0x33334
.4byte 0x4449091b # addiw x18, x18, 1092
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x66667fb7 # lui x31, 0x66667
.4byte 0x777f8f9b # addiw x31, x31, 1911
.4byte 0x01f96933 # or x18, x18, x31
.4byte 0x0312bc23 # sd x17, 56(x5) (neighbor sentinel below target line)
.4byte 0x0922b023 # sd x18, 128(x5) (neighbor sentinel above target line)
.4byte 0x30509073 # csrw mtvec, x1
.4byte 0x30201073 # csrw medeleg, x0
.4byte 0x400007b7 # lui x15, 0x40000
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0f000f93 # addi x31, x0, 240
.4byte 0x01f7e7b3 # or x15, x15, x31
.4byte 0x30a79073 # csrw menvcfg, x15
.4byte 0x800017b7 # lui x15, 0x80001
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x00080fb7 # lui x31, 0x80
.4byte 0x010f8f9b # addiw x31, x31, 16
.4byte 0x01f7e7b3 # or x15, x15, x31
.4byte 0x18079073 # csrw satp, x15
.4byte 0x12000073 # sfence.vma x0, x0 (order initial tables)
# 1a. M-mode: pending stores across both 32B sectors -> immediate cbo.clean (unaligned rs1)
.4byte 0x04028793 # addi x15, x5, 64
.4byte 0x04d28813 # addi x16, x5, 77
.4byte 0x01020a37 # lui x20, 0x1020
.4byte 0x304a0a1b # addiw x20, x20, 772
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x05060fb7 # lui x31, 0x5060
.4byte 0x708f8f9b # addiw x31, x31, 1800
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x11121ab7 # lui x21, 0x11121
.4byte 0x314a8a9b # addiw x21, x21, 788
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x15161fb7 # lui x31, 0x15161
.4byte 0x718f8f9b # addiw x31, x31, 1816
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x21222b37 # lui x22, 0x21222
.4byte 0x324b0b1b # addiw x22, x22, 804
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x25262fb7 # lui x31, 0x25262
.4byte 0x728f8f9b # addiw x31, x31, 1832
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x31323bb7 # lui x23, 0x31323
.4byte 0x334b8b9b # addiw x23, x23, 820
.4byte 0x020b9b93 # slli x23, x23, 32
.4byte 0x35363fb7 # lui x31, 0x35363
.4byte 0x738f8f9b # addiw x31, x31, 1848
.4byte 0x01fbebb3 # or x23, x23, x31
.4byte 0x0147b023 # sd x20, 0(x15) (pending sd +0 (sector 0))
.4byte 0x0157b423 # sd x21, 8(x15) (pending sd +8 (sector 0))
.4byte 0x0167a823 # sw x22, 16(x15) (pending sw +16 (sector 0))
.4byte 0x01679a23 # sh x22, 20(x15) (pending sh +20 (sector 0))
.4byte 0x01678b23 # sb x22, 22(x15) (pending sb +22 (sector 0))
.4byte 0x0377b023 # sd x23, 32(x15) (pending sd +32 (sector 1))
.4byte 0x0347bc23 # sd x20, 56(x15) (pending sd +56 (sector 1))
.4byte 0x0018200f # cbo.clean (x16) (immediate cbo.clean with 7 pending stores)
.4byte 0x0007bc03 # ld x24, 0(x15) (readback +0)
.4byte 0x0087bc83 # ld x25, 8(x15) (readback +8)
.4byte 0x0107bd03 # ld x26, 16(x15) (readback +16)
.4byte 0x0207bd83 # ld x27, 32(x15) (readback +32)
.4byte 0x0387be03 # ld x28, 56(x15) (readback +56)
.4byte 0x0382be83 # ld x29, 56(x5) (neighbor below untouched)
.4byte 0x0802bf03 # ld x30, 128(x5) (neighbor above untouched)
# 1b. M-mode: delayed-data store -> back-to-back cbo.clean + cbo.flush -> immediate younger store
.4byte 0xcafe0a37 # lui x20, 0xcafe0
.4byte 0x001a0a1b # addiw x20, x20, 1
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xbeef0fb7 # lui x31, 0xbeef0
.4byte 0x002f8f9b # addiw x31, x31, 2
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0xdead0ab7 # lui x21, 0xdead0
.4byte 0x003a8a9b # addiw x21, x21, 3
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xface0fb7 # lui x31, 0xface0
.4byte 0x004f8f9b # addiw x31, x31, 4
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x0147bc23 # sd x20, 24(x15) (delayed-data pending sd +24)
.4byte 0x0017a00f # cbo.clean (x15) (first back-to-back CMO (cbo.clean))
.4byte 0x0027a00f # cbo.flush (x15) (second back-to-back CMO (cbo.flush))
.4byte 0x0357b423 # sd x21, 40(x15) (younger store +40 right behind back-to-back CMOs)
.4byte 0x0187bc03 # ld x24, 24(x15) (readback +24)
.4byte 0x0287bc83 # ld x25, 40(x15) (readback +40)
# 2a. M-mode: 10-store SQ burst across two lines -> immediate cbo.flush on line 1 + cbo.clean on line 3
.4byte 0x06d28813 # addi x16, x5, 109
.4byte 0x0c028893 # addi x17, x5, 192
.4byte 0xa0a1aa37 # lui x20, 0xa0a1a
.4byte 0x2a3a0a1b # addiw x20, x20, 675
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xa4a5afb7 # lui x31, 0xa4a5a
.4byte 0x6a7f8f9b # addiw x31, x31, 1703
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0xb0b1bab7 # lui x21, 0xb0b1b
.4byte 0x2b3a8a9b # addiw x21, x21, 691
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xb4b5bfb7 # lui x31, 0xb4b5b
.4byte 0x6b7f8f9b # addiw x31, x31, 1719
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0xc0c1cb37 # lui x22, 0xc0c1c
.4byte 0x2c3b0b1b # addiw x22, x22, 707
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0xc4c5cfb7 # lui x31, 0xc4c5c
.4byte 0x6c7f8f9b # addiw x31, x31, 1735
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x0147b023 # sd x20, 0(x15) (line 1 pending sd +0)
.4byte 0x0157b423 # sd x21, 8(x15) (line 1 pending sd +8)
.4byte 0x0167a623 # sw x22, 12(x15) (line 1 pending sw +12)
.4byte 0x0357b023 # sd x21, 32(x15) (line 1 pending sd +32)
.4byte 0x03678823 # sb x22, 48(x15) (line 1 pending sb +48)
.4byte 0x0367bc23 # sd x22, 56(x15) (line 1 pending sd +56)
.4byte 0x0148b023 # sd x20, 0(x17) (line 3 pending sd +0)
.4byte 0x0158b823 # sd x21, 16(x17) (line 3 pending sd +16)
.4byte 0x0368b023 # sd x22, 32(x17) (line 3 pending sd +32)
.4byte 0x0348bc23 # sd x20, 56(x17) (line 3 pending sd +56)
.4byte 0x0028200f # cbo.flush (x16) (immediate cbo.flush on line 1)
.4byte 0x0018a00f # cbo.clean (x17) (immediate cbo.clean on line 3)
.4byte 0x0007bc03 # ld x24, 0(x15) (reload line 1 +0)
.4byte 0x0087bc83 # ld x25, 8(x15) (reload line 1 +8)
.4byte 0x0207bd03 # ld x26, 32(x15) (reload line 1 +32)
.4byte 0x0307bd83 # ld x27, 48(x15) (reload line 1 +48)
.4byte 0x0387be03 # ld x28, 56(x15) (reload line 1 +56)
.4byte 0x0008be83 # ld x29, 0(x17) (readback line 3 +0)
.4byte 0x0388bf03 # ld x30, 56(x17) (readback line 3 +56)
# 2b. M-mode: delayed-data pending store -> immediate cbo.flush -> immediate younger overwrite of same offset
.4byte 0x11112a37 # lui x20, 0x11112
.4byte 0x222a0a1b # addiw x20, x20, 546
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x33334fb7 # lui x31, 0x33334
.4byte 0x444f8f9b # addiw x31, x31, 1092
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x99999ab7 # lui x21, 0x99999
.4byte 0x888a8a9b # addiw x21, x21, -1912
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x77776fb7 # lui x31, 0x77776
.4byte 0x666f8f9b # addiw x31, x31, 1638
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x0147b023 # sd x20, 0(x15) (older delayed-data pending sd +0)
.4byte 0x0027a00f # cbo.flush (x15) (immediate cbo.flush)
.4byte 0x0157b023 # sd x21, 0(x15) (younger overwrite sd +0 right behind cbo.flush)
.4byte 0x0007bc03 # ld x24, 0(x15) (must see younger overwrite)
# 3a. M-mode: delayed pending store A -> immediate cbo.inval -> younger store B (must return B)
.4byte 0x5555ba37 # lui x20, 0x5555b
.4byte 0xaaaa0a1b # addiw x20, x20, -1366
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x5555bfb7 # lui x31, 0x5555b
.4byte 0xaaaf8f9b # addiw x31, x31, -1366
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0xf0f01ab7 # lui x21, 0xf0f01
.4byte 0xf0fa8a9b # addiw x21, x21, -241
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xe1e12fb7 # lui x31, 0xe1e12
.4byte 0xe1ef8f9b # addiw x31, x31, -482
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x0147b423 # sd x20, 8(x15) (older delayed pending sd A)
.4byte 0x0007a00f # cbo.inval (x15) (immediate cbo.inval)
.4byte 0x0157b423 # sd x21, 8(x15) (younger overwrite sd B)
.4byte 0x0087bc03 # ld x24, 8(x15) (must return B (older store A must not drain after inval/B))
# 3b. M-mode: clean backing X -> pending store X -> immediate cbo.inval -> reload X
.4byte 0x1357ab37 # lui x22, 0x1357a
.4byte 0xbdfb0b1b # addiw x22, x22, -1057
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x2468bfb7 # lui x31, 0x2468b
.4byte 0xce0f8f9b # addiw x31, x31, -800
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x0167b823 # sd x22, 16(x15) (write X)
.4byte 0x0017a00f # cbo.clean (x15) (clean X to DDR backing)
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fb4b33 # xor x22, x22, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fb4b33 # xor x22, x22, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x0167b823 # sd x22, 16(x15) (pending store X)
.4byte 0x0007a00f # cbo.inval (x15) (immediate cbo.inval)
.4byte 0x0107bc83 # ld x25, 16(x15) (reload X (matches Sail))
# 3c. Low BRAM (uncached): precise BRAM stores -> cbo.inval (ordered no-op) -> readback intact
.4byte 0x7788aa37 # lui x20, 0x7788a
.4byte 0x9aaa0a1b # addiw x20, x20, -1622
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xbbccefb7 # lui x31, 0xbbcce
.4byte 0xdeef8f9b # addiw x31, x31, -530
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0146b023 # sd x20, 0(x13) (precise BRAM sd +0)
.4byte 0x0146a423 # sw x20, 8(x13) (precise BRAM sw +8)
.4byte 0x01368813 # addi x16, x13, 19
.4byte 0x0008200f # cbo.inval (x16) (cbo.inval on low BRAM (no discard))
.4byte 0x0006bc03 # ld x24, 0(x13) (BRAM +0 intact)
.4byte 0x0086ec83 # lwu x25, 8(x13) (BRAM +8 intact)
# 4a. S-mode menvcfg.CBIE=01 (flush-on-inval): pending stores -> cbo.inval -> younger store -> readback all
.4byte 0x400007b7 # lui x15, 0x40000
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0d000f93 # addi x31, x0, 208
.4byte 0x01f7e7b3 # or x15, x15, x31
.4byte 0x30a79073 # csrw menvcfg, x15
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
.4byte 0x04030813 # addi x16, x6, 64
.4byte 0x05530893 # addi x17, x6, 85
.4byte 0x0a1b3a37 # lui x20, 0xa1b3
.4byte 0xc3da0a1b # addiw x20, x20, -963
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x4e5f6fb7 # lui x31, 0x4e5f6
.4byte 0x071f8f9b # addiw x31, x31, 113
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x8293aab7 # lui x21, 0x8293a
.4byte 0x4b5a8a9b # addiw x21, x21, 1205
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xc6d7ffb7 # lui x31, 0xc6d7f
.4byte 0x8f9f8f9b # addiw x31, x31, -1799
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x55667b37 # lui x22, 0x55667
.4byte 0x788b0b1b # addiw x22, x22, 1928
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x99aacfb7 # lui x31, 0x99aac
.4byte 0xbccf8f9b # addiw x31, x31, -1076
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x01483023 # sd x20, 0(x16) (S-mode delayed pending sd +0)
.4byte 0x03583023 # sd x21, 32(x16) (S-mode pending sd +32 (sector 1))
.4byte 0x0008a00f # cbo.inval (x17) (S-mode cbo.inval with CBIE=01 MUST flush, not discard)
.4byte 0x01683823 # sd x22, 16(x16) (younger store +16 behind CBIE=01 cbo.inval)
.4byte 0x00083c03 # ld x24, 0(x16) (must return new +0)
.4byte 0x01083c83 # ld x25, 16(x16) (must return younger +16)
.4byte 0x02083d03 # ld x26, 32(x16) (must return new +32)
# 4b. S-mode Sv39: pending store via VA_RW -> immediate cbo.clean/flush via VA_RO (W=0,D=0) and VA_NC/VA_IO
.4byte 0x04738893 # addi x17, x7, 71
.4byte 0xfeed1a37 # lui x20, 0xfeed1
.4byte 0x234a0a1b # addiw x20, x20, 564
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xcafe5fb7 # lui x31, 0xcafe5
.4byte 0x678f8f9b # addiw x31, x31, 1656
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x01483c23 # sd x20, 24(x16) (pending sd via VA_RW)
.4byte 0x0018a00f # cbo.clean (x17) (immediate cbo.clean via R-only/D=0 VA_RO)
.4byte 0x0583bc03 # ld x24, 88(x7) (readback +24 via VA_RO)
.4byte 0xbeefaab7 # lui x21, 0xbeefa
.4byte 0xabca8a9b # addiw x21, x21, -1348
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xdeadefb7 # lui x31, 0xdeade
.4byte 0xef0f8f9b # addiw x31, x31, -272
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x03583423 # sd x21, 40(x16) (pending sd via VA_RW)
.4byte 0x0028a00f # cbo.flush (x17) (immediate cbo.flush via R-only/D=0 VA_RO)
.4byte 0x06833c83 # ld x25, 104(x6) (reload +40 via VA_RW)
.4byte 0x04048913 # addi x18, x9, 64
.4byte 0x42424b37 # lui x22, 0x42424
.4byte 0x343b0b1b # addiw x22, x22, 835
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x44444fb7 # lui x31, 0x44444
.4byte 0x545f8f9b # addiw x31, x31, 1349
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x03683823 # sd x22, 48(x16) (pending sd via VA_RW)
.4byte 0x0029200f # cbo.flush (x18) (immediate cbo.flush via Svpbmt NC VA)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0704bd03 # ld x26, 112(x9) (readback +48 via NC VA)
.4byte 0x07053d83 # ld x27, 112(x10) (readback +48 via IO VA)
# 4c. S-mode menvcfg.CBIE=11 (real invalidate): delayed store A -> cbo.inval -> store B, and clean-backing reload
.4byte 0x00000073 # ecall
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x400007b7 # lui x15, 0x40000
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0f000f93 # addi x31, x0, 240
.4byte 0x01f7e7b3 # or x15, x15, x31
.4byte 0x30a79073 # csrw menvcfg, x15
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
.4byte 0x05530913 # addi x18, x6, 85
.4byte 0x1a2b4a37 # lui x20, 0x1a2b4
.4byte 0xc4da0a1b # addiw x20, x20, -947
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x5e6f7fb7 # lui x31, 0x5e6f7
.4byte 0x081f8f9b # addiw x31, x31, 129
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x81707ab7 # lui x21, 0x81707
.4byte 0xf5ea8a9b # addiw x21, x21, -162
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x4d3c3fb7 # lui x31, 0x4d3c3
.4byte 0xb1af8f9b # addiw x31, x31, -1254
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x01483423 # sd x20, 8(x16) (S-mode delayed pending sd A (+8))
.4byte 0x0009200f # cbo.inval (x18) (S-mode cbo.inval with menvcfg.CBIE=11 (invalidate))
.4byte 0x01583423 # sd x21, 8(x16) (S-mode younger overwrite sd B (+8))
.4byte 0x00883c03 # ld x24, 8(x16) (must return B (older store A must not drain after inval/B))
.4byte 0x2468bb37 # lui x22, 0x2468b
.4byte 0xce0b0b1b # addiw x22, x22, -800
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x1357afb7 # lui x31, 0x1357a
.4byte 0xbdff8f9b # addiw x31, x31, -1057
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x01683823 # sd x22, 16(x16) (S-mode write X (+16))
.4byte 0x0018200f # cbo.clean (x16) (S-mode clean X to DDR backing)
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fb4b33 # xor x22, x22, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fb4b33 # xor x22, x22, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x01683823 # sd x22, 16(x16) (S-mode delayed pending store X (+16))
.4byte 0x0008200f # cbo.inval (x16) (S-mode cbo.inval with menvcfg.CBIE=11 (invalidate))
.4byte 0x01083c83 # ld x25, 16(x16) (S-mode reload X (matches Sail))
# 5a. S-mode: pending stores via VA_RW -> immediate cbo.zero via VA_RO (W=0) -> page fault 15, stores intact
.4byte 0x10102a37 # lui x20, 0x10102
.4byte 0x020a0a1b # addiw x20, x20, 32
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x30304fb7 # lui x31, 0x30304
.4byte 0x040f8f9b # addiw x31, x31, 64
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x50506ab7 # lui x21, 0x50506
.4byte 0x060a8a9b # addiw x21, x21, 96
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x70708fb7 # lui x31, 0x70708
.4byte 0x080f8f9b # addiw x31, x31, 128
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x01483023 # sd x20, 0(x16) (pending delayed sd +0)
.4byte 0x03583023 # sd x21, 32(x16) (pending sd +32)
.4byte 0x0048a00f # cbo.zero (x17) (cbo.zero via VA_RO -> store page fault (15))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x0402bc03 # ld x24, 64(x5) (M-mode readback +0: pending store survived fault)
.4byte 0x0602bc83 # ld x25, 96(x5) (M-mode readback +32: pending store survived fault)
# 5b. S-mode: pending stores via VA_RW -> immediate cbo.zero via VA_CLEAN (R/W, D=0) -> page fault 15, stores intact
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
.4byte 0x04940913 # addi x18, x8, 73
.4byte 0x9090aa37 # lui x20, 0x9090a
.4byte 0x0a0a0a1b # addiw x20, x20, 160
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xb0b0cfb7 # lui x31, 0xb0b0c
.4byte 0x0c0f8f9b # addiw x31, x31, 192
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x01483423 # sd x20, 8(x16) (pending sd +8)
.4byte 0x0049200f # cbo.zero (x18) (cbo.zero via D=0 VA_CLEAN -> store page fault (15))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x0482bc03 # ld x24, 72(x5) (M-mode readback +8: pending store survived D=0 fault)
# 5c. M-mode MPRV=1 MPP=S: pending store via VA_RW -> immediate cbo.zero via VA_RO -> fault 15, store intact
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x000217b7 # lui x15, 0x21
.4byte 0x8007879b # addiw x15, x15, -2048
.4byte 0x3007a073 # csrs mstatus, x15
.4byte 0x31323a37 # lui x20, 0x31323
.4byte 0x334a0a1b # addiw x20, x20, 820
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x35363fb7 # lui x31, 0x35363
.4byte 0x738f8f9b # addiw x31, x31, 1848
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x03483423 # sd x20, 40(x16) (MPRV=S pending sd +40)
.4byte 0x0048a00f # cbo.zero (x17) (MPRV=S cbo.zero via VA_RO -> store page fault (15))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x000207b7 # lui x15, 0x20
.4byte 0x3007b073 # csrc mstatus, x15
.4byte 0x0682bc03 # ld x24, 104(x5) (M-mode readback +40: MPRV=S pending store survived fault)
# 5d. S-mode menvcfg.CBZE=0, CBIE=00: pending stores -> cbo.zero / cbo.inval trap illegal (2), stores intact
.4byte 0x400007b7 # lui x15, 0x40000
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x04000f93 # addi x31, x0, 64
.4byte 0x01f7e7b3 # or x15, x15, x31
.4byte 0x30a79073 # csrw menvcfg, x15
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
.4byte 0xdeadca37 # lui x20, 0xdeadc
.4byte 0x0dea0a1b # addiw x20, x20, 222
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x1234bfb7 # lui x31, 0x1234b
.4byte 0xbcdf8f9b # addiw x31, x31, -1075
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x01483823 # sd x20, 16(x16) (pending sd +16)
.4byte 0x0048200f # cbo.zero (x16) (cbo.zero with CBZE=0 -> illegal instruction (2))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x0502bc03 # ld x24, 80(x5) (M-mode readback +16: pending store survived CBZE=0 trap)
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
.4byte 0xabcd1ab7 # lui x21, 0xabcd1
.4byte 0x234a8a9b # addiw x21, x21, 564
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xc0deefb7 # lui x31, 0xc0dee
.4byte 0xeadf8f9b # addiw x31, x31, -339
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x01583c23 # sd x21, 24(x16) (pending sd +24)
.4byte 0x0008200f # cbo.inval (x16) (cbo.inval with CBIE=00 -> illegal instruction (2))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x0582bc03 # ld x24, 88(x5) (M-mode readback +24: pending store survived CBIE=00 trap)
# 5e. U-mode senvcfg.CBIE=01, CBCFE=1, CBZE=0: cbo.inval flushes pending store; cbo.zero traps illegal (2)
.4byte 0x400007b7 # lui x15, 0x40000
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0f000f93 # addi x31, x0, 240
.4byte 0x01f7e7b3 # or x15, x15, x31
.4byte 0x30a79073 # csrw menvcfg, x15
.4byte 0x05000793 # addi x15, x0, 80
.4byte 0x10a79073 # csrw senvcfg, x15
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x34161073 # csrw mepc, x12
.4byte 0x30200073 # mret (-> U)
.4byte 0x04058993 # addi x19, x11, 64
.4byte 0xf1f2fa37 # lui x20, 0xf1f2f
.4byte 0x3f4a0a1b # addiw x20, x20, 1012
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xf5f6ffb7 # lui x31, 0xf5f6f
.4byte 0x7f8f8f9b # addiw x31, x31, 2040
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0349b823 # sd x20, 48(x19) (U-mode pending sd +48)
.4byte 0x0009a00f # cbo.inval (x19) (U-mode cbo.inval with senvcfg.CBIE=01 MUST flush)
.4byte 0x0309bc03 # ld x24, 48(x19) (U-mode readback +48 intact)
.4byte 0x01020ab7 # lui x21, 0x1020
.4byte 0x304a8a9b # addiw x21, x21, 772
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xf8f7ffb7 # lui x31, 0xf8f7f
.4byte 0x6f5f8f9b # addiw x31, x31, 1781
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0359bc23 # sd x21, 56(x19) (U-mode pending sd +56)
.4byte 0x0049a00f # cbo.zero (x19) (U-mode cbo.zero with senvcfg.CBZE=0 -> illegal instruction (2))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x0782bc83 # ld x25, 120(x5) (M-mode readback +56: U-mode pending store survived CBZE=0 trap)
# 5f. U-mode menvcfg.CBIE=11, senvcfg.CBIE=11 (real invalidate): delayed store A -> cbo.inval -> store B, and clean-backing reload
.4byte 0x07000793 # addi x15, x0, 112
.4byte 0x10a79073 # csrw senvcfg, x15
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x34161073 # csrw mepc, x12
.4byte 0x30200073 # mret (-> U)
.4byte 0x05758913 # addi x18, x11, 87
.4byte 0x33445a37 # lui x20, 0x33445
.4byte 0x566a0a1b # addiw x20, x20, 1382
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x7788afb7 # lui x31, 0x7788a
.4byte 0x9aaf8f9b # addiw x31, x31, -1622
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0xaa999ab7 # lui x21, 0xaa999
.4byte 0x877a8a9b # addiw x21, x21, -1929
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x66554fb7 # lui x31, 0x66554
.4byte 0x433f8f9b # addiw x31, x31, 1075
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x0149bc23 # sd x20, 24(x19) (U-mode delayed pending sd A (+24))
.4byte 0x0009200f # cbo.inval (x18) (U-mode cbo.inval with menvcfg/senvcfg.CBIE=11 (invalidate))
.4byte 0x0159bc23 # sd x21, 24(x19) (U-mode younger overwrite sd B (+24))
.4byte 0x0189bc03 # ld x24, 24(x19) (U-mode must return B (older store A must not drain after inval/B))
.4byte 0x0f1e3b37 # lui x22, 0xf1e3
.4byte 0xd3cb0b1b # addiw x22, x22, -708
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x4b5a7fb7 # lui x31, 0x4b5a7
.4byte 0x978f8f9b # addiw x31, x31, -1672
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x0369b023 # sd x22, 32(x19) (U-mode write X (+32))
.4byte 0x0019a00f # cbo.clean (x19) (U-mode clean X to DDR backing)
.4byte 0x1df00f93 # addi x31, x0, 479 (delay chain: load Q7 = floor((2^64-1)/2187) into x31)
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x3abf8f93 # addi x31, x31, 939
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x203f8f93 # addi x31, x31, 515
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x7d6f8f93 # addi x31, x31, 2006
.4byte 0x00bf9f93 # slli x31, x31, 11
.4byte 0x65ff8f93 # addi x31, x31, 1631
.4byte 0x01fb4b33 # xor x22, x22, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fb4b33 # xor x22, x22, x31 (restore original value with seven dependent divisions by 3)
.4byte 0x0369b023 # sd x22, 32(x19) (U-mode delayed pending store X (+32))
.4byte 0x0009a00f # cbo.inval (x19) (U-mode cbo.inval with menvcfg/senvcfg.CBIE=11 (invalidate))
.4byte 0x0209bc83 # ld x25, 32(x19) (U-mode reload X (matches Sail))
.4byte 0x00000073 # ecall
.4byte 0x34202b73 # csrr x22, mcause
# 5g. M-mode device window & unmapped PA: precise device / pending DDR store -> cbo.zero -> store access fault (7), stores intact
.4byte 0xcafe1a37 # lui x20, 0xcafe1
.4byte 0x122a0a1b # addiw x20, x20, 290
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x33445fb7 # lui x31, 0x33445
.4byte 0x566f8f9b # addiw x31, x31, 1382
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x01473023 # sd x20, 0(x14) (precise device store at 0x4000_0040)
.4byte 0x00570813 # addi x16, x14, 5
.4byte 0x0048200f # cbo.zero (x16) (cbo.zero on device window -> store access fault (7))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x00073c03 # ld x24, 0(x14) (device store survived cbo.zero access fault)
.4byte 0x87654ab7 # lui x21, 0x87654
.4byte 0x321a8a9b # addiw x21, x21, 801
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x99887fb7 # lui x31, 0x99887
.4byte 0x766f8f9b # addiw x31, x31, 1894
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x400318b7 # lui x17, 0x40031
.4byte 0x0078889b # addiw x17, x17, 7
.4byte 0x0552b023 # sd x21, 64(x5) (pending cached DDR store before unmapped cbo.zero)
.4byte 0x0048a00f # cbo.zero (x17) (cbo.zero past MMIO -> store access fault (7))
.4byte 0x34202b73 # csrr x22, mcause
.4byte 0x34302bf3 # csrr x23, mtval
.4byte 0x0402bc83 # ld x25, 64(x5) (cached DDR pending store survived unmapped cbo.zero access fault)
