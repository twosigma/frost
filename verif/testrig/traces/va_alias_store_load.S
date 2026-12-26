# Directed TestRIG gap trace 2: Virtual-address aliasing to one physical page.
# Maps one cached DDR page through distinct page-colored VAs (VA1/VA2/VA3),
# a negative canonical VA, a 4 KiB + 2 MiB megapage alias, cross-ASID
# aliases without SFENCE.VMA, S-mode/U-mode aliases, and a low-BRAM alias.
# Exercises immediate store-to-load forwarding, delayed-data and delayed-address
# stores, multi-store same-dword forwarding, L0 cache invalidation, mixed-width
# overlaps, and aligned/misaligned accesses (including 64B line & 4 KiB page crosses).
.noshrink
# Setup Sv39 tables for VA aliasing scenarios
.4byte 0x10000093 # addi x1, x0, 256
.4byte 0x00300113 # addi x2, x0, 3
.4byte 0x000021b7 # lui x3, 0x2
.4byte 0x8001819b # addiw x3, x3, -2048
.4byte 0x00001237 # lui x4, 0x1
.4byte 0x8002021b # addiw x4, x4, -2048
.4byte 0x800022b7 # lui x5, 0x80002
.4byte 0x02029293 # slli x5, x5, 32
.4byte 0x0202d293 # srli x5, x5, 32
.4byte 0x80004337 # lui x6, 0x80004
.4byte 0x02031313 # slli x6, x6, 32
.4byte 0x02035313 # srli x6, x6, 32
.4byte 0xc00053b7 # lui x7, 0xc0005
.4byte 0x80006437 # lui x8, 0x80006
.4byte 0x02041413 # slli x8, x8, 32
.4byte 0x02045413 # srli x8, x8, 32
.4byte 0x802004b7 # lui x9, 0x80200
.4byte 0x02049493 # slli x9, x9, 32
.4byte 0x0204d493 # srli x9, x9, 32
.4byte 0x80007537 # lui x10, 0x80007
.4byte 0x02051513 # slli x10, x10, 32
.4byte 0x02055513 # srli x10, x10, 32
.4byte 0x800085b7 # lui x11, 0x80008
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
.4byte 0x015f8f9b # addiw x31, x31, 21
.4byte 0x01f6e6b3 # or x13, x13, x31
.4byte 0x8000b737 # lui x14, 0x8000b
.4byte 0x02071713 # slli x14, x14, 32
.4byte 0x02075713 # srli x14, x14, 32
.4byte 0x800097b7 # lui x15, 0x80009
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0207d793 # srli x15, x15, 32
.4byte 0x8000a837 # lui x16, 0x8000a
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x800108b7 # lui x17, 0x80010
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x0cf00913 # addi x18, x0, 207
.4byte 0x0128b023 # sd x18, 0(x17) (root[0]: low BRAM S-mode gigapage)
.4byte 0x20004937 # lui x18, 0x20004
.4byte 0x4019091b # addiw x18, x18, 1025
.4byte 0x0128b823 # sd x18, 16(x17) (root[2] -> l1_pos)
.4byte 0x800119b7 # lui x19, 0x80011
.4byte 0xff89899b # addiw x19, x19, -8
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x0209d993 # srli x19, x19, 32
.4byte 0x20005937 # lui x18, 0x20005
.4byte 0xc019091b # addiw x18, x18, -1023
.4byte 0x0129b023 # sd x18, 0(x19) (root[511] -> l1_neg)
.4byte 0x800118b7 # lui x17, 0x80011
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x20005937 # lui x18, 0x20005
.4byte 0x8019091b # addiw x18, x18, -2047
.4byte 0x0128b023 # sd x18, 0(x17) (l1_pos[0] -> l0_pos)
.4byte 0x20080937 # lui x18, 0x20080
.4byte 0x0c79091b # addiw x18, x18, 199
.4byte 0x0128b423 # sd x18, 8(x17) (l1_pos[1]: 2 MiB megapage -> PA_MEGA)
.4byte 0x800128b7 # lui x17, 0x80012
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x20002937 # lui x18, 0x20002
.4byte 0x8c79091b # addiw x18, x18, -1849
.4byte 0x0128b823 # sd x18, 16(x17) (l0_pos[2]: VA1 -> PA_SHARED)
.4byte 0x0328b023 # sd x18, 32(x17) (l0_pos[4]: VA2 -> PA_SHARED)
.4byte 0x20002937 # lui x18, 0x20002
.4byte 0xcc79091b # addiw x18, x18, -825
.4byte 0x0128bc23 # sd x18, 24(x17) (l0_pos[3]: VA1+4K -> PA_SHARED2)
.4byte 0x0328b423 # sd x18, 40(x17) (l0_pos[5]: VA2+4K -> PA_SHARED2)
.4byte 0x20080937 # lui x18, 0x20080
.4byte 0x0c79091b # addiw x18, x18, 199
.4byte 0x0328b823 # sd x18, 48(x17) (l0_pos[6]: VA_4K -> PA_MEGA (4 KiB))
.4byte 0x20002937 # lui x18, 0x20002
.4byte 0x8d79091b # addiw x18, x18, -1833
.4byte 0x0328bc23 # sd x18, 56(x17) (l0_pos[7]: VA_U -> PA_SHARED (U))
.4byte 0x20002937 # lui x18, 0x20002
.4byte 0x0db9091b # addiw x18, x18, 219
.4byte 0x0528b023 # sd x18, 64(x17) (l0_pos[8]: VA_UCODE (U RX))
.4byte 0x00001937 # lui x18, 0x1
.4byte 0x0c79091b # addiw x18, x18, 199
.4byte 0x0528b423 # sd x18, 72(x17) (l0_pos[9]: VA_BRAM1 -> PA_BRAM)
.4byte 0x0528b823 # sd x18, 80(x17) (l0_pos[10]: VA_BRAM2 -> PA_BRAM)
.4byte 0x800138b7 # lui x17, 0x80013
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x20005937 # lui x18, 0x20005
.4byte 0x0019091b # addiw x18, x18, 1
.4byte 0x0128b023 # sd x18, 0(x17) (l1_neg[0] -> l0_neg)
.4byte 0x800148b7 # lui x17, 0x80014
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x20002937 # lui x18, 0x20002
.4byte 0x8c79091b # addiw x18, x18, -1849
.4byte 0x0328b423 # sd x18, 40(x17) (l0_neg[5]: VA_NEG -> PA_SHARED)
.4byte 0x800158b7 # lui x17, 0x80015
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x0cf00913 # addi x18, x0, 207
.4byte 0x0128b023 # sd x18, 0(x17) (root2[0]: low BRAM S-mode gigapage)
.4byte 0x20006937 # lui x18, 0x20006
.4byte 0x8019091b # addiw x18, x18, -2047
.4byte 0x0128b823 # sd x18, 16(x17) (root2[2] -> l1_2)
.4byte 0x800168b7 # lui x17, 0x80016
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x20006937 # lui x18, 0x20006
.4byte 0xc019091b # addiw x18, x18, -1023
.4byte 0x0128b023 # sd x18, 0(x17) (l1_2[0] -> l0_2)
.4byte 0x800178b7 # lui x17, 0x80017
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x20002937 # lui x18, 0x20002
.4byte 0x8c79091b # addiw x18, x18, -1849
.4byte 0x0528bc23 # sd x18, 88(x17) (l0_2[11]: VA_ASID2 -> PA_SHARED)
.4byte 0x30509073 # csrw mtvec, x1
.4byte 0x30201073 # csrw medeleg, x0
.4byte 0x18061073 # csrw satp, x12
.4byte 0x12000073 # sfence.vma x0, x0 (order initial tables)
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
# 1a. Warm L0 via VA2, store via VA1, immediately load via VA2
.4byte 0x010209b7 # lui x19, 0x1020
.4byte 0x3049899b # addiw x19, x19, 772
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x05060fb7 # lui x31, 0x5060
.4byte 0x708f8f9b # addiw x31, x31, 1800
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x01333023 # sd x19, 0(x6) (seed via VA2)
.4byte 0x00033a03 # ld x20, 0(x6) (warm L0 via VA2)
.4byte 0xf1e2dab7 # lui x21, 0xf1e2d
.4byte 0x3c4a8a9b # addiw x21, x21, 964
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xb5a69fb7 # lui x31, 0xb5a69
.4byte 0x788f8f9b # addiw x31, x31, 1928
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0152b023 # sd x21, 0(x5) (store via VA1)
.4byte 0x00033b03 # ld x22, 0(x6) (immediate load via VA2 (must see VA1 store))
.4byte 0x0002bb83 # ld x23, 0(x5) (verify via VA1)
# 1b. Delayed-data store via VA1 -> younger overwrite via VA2 -> immediate load via VA1 & VA2
.4byte 0xcafeca37 # lui x20, 0xcafec
.4byte 0xabea0a1b # addiw x20, x20, -1346
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xdeadcfb7 # lui x31, 0xdeadc
.4byte 0xeeff8f9b # addiw x31, x31, -273
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x12345ab7 # lui x21, 0x12345
.4byte 0x678a8a9b # addiw x21, x21, 1656
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x9abcefb7 # lui x31, 0x9abce
.4byte 0xef0f8f9b # addiw x31, x31, -272
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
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
.4byte 0x01fa4a33 # xor x20, x20, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fa4a33 # xor x20, x20, x31 (restore original value after five dependent divides by 3)
.4byte 0x0142b423 # sd x20, 8(x5) (delayed-data older store via VA1)
.4byte 0x00833b03 # ld x22, 8(x6) (immediate load via VA2 sees older delayed store)
.4byte 0x01533423 # sd x21, 8(x6) (younger store to same PA via VA2)
.4byte 0x0082bb83 # ld x23, 8(x5) (immediate load via VA1 sees younger VA2 store)
.4byte 0x00833c03 # ld x24, 8(x6) (verify via VA2)
# 1c. Delayed-address store via VA1 -> immediate load via VA2 (memory-order hazard)
.4byte 0x11111a37 # lui x20, 0x11111
.4byte 0x111a0a1b # addiw x20, x20, 273
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x11111fb7 # lui x31, 0x11111
.4byte 0x111f8f9b # addiw x31, x31, 273
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x01433823 # sd x20, 16(x6) (seed +16 via VA2)
.4byte 0x01033b83 # ld x23, 16(x6) (warm L0 at +16 via VA2)
.4byte 0x00028c33 # add x24, x5, x0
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
.4byte 0x01fc4c33 # xor x24, x24, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fc4c33 # xor x24, x24, x31 (restore original value after five dependent divides by 3)
.4byte 0x22223ab7 # lui x21, 0x22223
.4byte 0x333a8a9b # addiw x21, x21, 819
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x44445fb7 # lui x31, 0x44445
.4byte 0x555f8f9b # addiw x31, x31, 1365
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x015c3823 # sd x21, 16(x24) (delayed-address store via VA1)
.4byte 0x01033b03 # ld x22, 16(x6) (speculative load via VA2 must replay / see new value)
# 2a. Full sd via VA1 -> narrow signed/unsigned loads via VA2
.4byte 0x89abdab7 # lui x21, 0x89abd
.4byte 0xdefa8a9b # addiw x21, x21, -529
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x01234fb7 # lui x31, 0x1234
.4byte 0x567f8f9b # addiw x31, x31, 1383
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0152bc23 # sd x21, 24(x5) (sd via VA1)
.4byte 0x01834b03 # lbu x22, 24(x6) (lbu +0 via VA2)
.4byte 0x01f30b83 # lb x23, 31(x6) (lb +7 via VA2)
.4byte 0x01a35c03 # lhu x24, 26(x6) (lhu +2 via VA2)
.4byte 0x01e31c83 # lh x25, 30(x6) (lh +6 via VA2)
.4byte 0x01c36d03 # lwu x26, 28(x6) (lwu +4 via VA2)
.4byte 0x01c32d83 # lw x27, 28(x6) (lw +4 via VA2)
# 2b. Partial sb/sh/sw via VA1 and VA2 interleaved -> full ld via both
.4byte 0x11223a37 # lui x20, 0x11223
.4byte 0x344a0a1b # addiw x20, x20, 836
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x55667fb7 # lui x31, 0x55667
.4byte 0x788f8f9b # addiw x31, x31, 1928
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0xaabbdab7 # lui x21, 0xaabbd
.4byte 0xcdda8a9b # addiw x21, x21, -803
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xeeffafb7 # lui x31, 0xeeffa
.4byte 0x900f8f9b # addiw x31, x31, -1792
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0342b023 # sd x20, 32(x5) (sd base via VA1)
.4byte 0x03532023 # sw x21, 32(x6) (sw low word via VA2)
.4byte 0x03429223 # sh x20, 36(x5) (sh +4 via VA1)
.4byte 0x035303a3 # sb x21, 39(x6) (sb +7 via VA2)
.4byte 0x0202bb03 # ld x22, 32(x5) (ld merged via VA1)
.4byte 0x02033b83 # ld x23, 32(x6) (ld merged via VA2)
# 3a. Misaligned sd crossing 64B line via VA1 -> aligned & misaligned loads via VA2
.4byte 0x00112a37 # lui x20, 0x112
.4byte 0x233a0a1b # addiw x20, x20, 563
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x44556fb7 # lui x31, 0x44556
.4byte 0x677f8f9b # addiw x31, x31, 1655
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x8899bab7 # lui x21, 0x8899b
.4byte 0xabba8a9b # addiw x21, x21, -1349
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xccddffb7 # lui x31, 0xccddf
.4byte 0xefff8f9b # addiw x31, x31, -257
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0342bc23 # sd x20, 56(x5) (seed +56 via VA1)
.4byte 0x0552b023 # sd x21, 64(x5) (seed +64 via VA1)
.4byte 0xfeee0c37 # lui x24, 0xfeee0
.4byte 0xacec0c1b # addiw x24, x24, -1330
.4byte 0x020c1c13 # slli x24, x24, 32
.4byte 0x12345fb7 # lui x31, 0x12345
.4byte 0x678f8f9b # addiw x31, x31, 1656
.4byte 0x01fc6c33 # or x24, x24, x31
.4byte 0x0382bea3 # sd x24, 61(x5) (misaligned sd crossing 64B line via VA1)
.4byte 0x03833c83 # ld x25, 56(x6) (aligned ld +56 via VA2)
.4byte 0x04033d03 # ld x26, 64(x6) (aligned ld +64 via VA2)
.4byte 0x03d33d83 # ld x27, 61(x6) (misaligned ld +61 via VA2)
.4byte 0x03432da3 # sw x20, 59(x6) (misaligned sw +59 via VA2)
.4byte 0x0382be03 # ld x28, 56(x5) (aligned ld +56 via VA1)
.4byte 0x03b2ee83 # lwu x29, 59(x5) (misaligned lwu +59 via VA1)
# 3b. Misaligned sd crossing 4 KiB page boundary (PA_SHARED -> PA_SHARED2) via VA1 -> loads via VA2
.4byte 0x80003937 # lui x18, 0x80003
.4byte 0xff89091b # addiw x18, x18, -8
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x02095913 # srli x18, x18, 32
.4byte 0x800059b7 # lui x19, 0x80005
.4byte 0xff89899b # addiw x19, x19, -8
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x0209d993 # srli x19, x19, 32
.4byte 0x01234a37 # lui x20, 0x1234
.4byte 0x567a0a1b # addiw x20, x20, 1383
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x89abdfb7 # lui x31, 0x89abd
.4byte 0xdeff8f9b # addiw x31, x31, -529
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0xfedccab7 # lui x21, 0xfedcc
.4byte 0xa98a8a9b # addiw x21, x21, -1384
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x76543fb7 # lui x31, 0x76543
.4byte 0x210f8f9b # addiw x31, x31, 528
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x01493023 # sd x20, 0(x18) (seed page-end via VA1+0xFF8)
.4byte 0x01593423 # sd x21, 8(x18) (seed next-page via VA1+0x1000)
.4byte 0xcafefc37 # lui x24, 0xcafef
.4byte 0x00dc0c1b # addiw x24, x24, 13
.4byte 0x020c1c13 # slli x24, x24, 32
.4byte 0xdeadcfb7 # lui x31, 0xdeadc
.4byte 0x0def8f9b # addiw x31, x31, 222
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fc6c33 # or x24, x24, x31
.4byte 0x018932a3 # sd x24, 5(x18) (cross-page misaligned sd via VA1+0xFFD)
.4byte 0x0009bc83 # ld x25, 0(x19) (aligned ld via VA2+0xFF8)
.4byte 0x0089bd03 # ld x26, 8(x19) (aligned ld via VA2+0x1000)
.4byte 0x0059bd83 # ld x27, 5(x19) (cross-page misaligned ld via VA2+0xFFD)
# 4. Positive VA1 <-> Negative canonical VA_NEG alias
.4byte 0x0f1e3ab7 # lui x21, 0xf1e3
.4byte 0xd3ca8a9b # addiw x21, x21, -708
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x4b5a7fb7 # lui x31, 0x4b5a7
.4byte 0x978f8f9b # addiw x31, x31, -1672
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0552b823 # sd x21, 80(x5) (sd via VA1)
.4byte 0x0503bb03 # ld x22, 80(x7) (immediate ld via VA_NEG)
.4byte 0x78696bb7 # lui x23, 0x78696
.4byte 0xa4bb8b9b # addiw x23, x23, -1461
.4byte 0x020b9b93 # slli x23, x23, 32
.4byte 0x3c2d2fb7 # lui x31, 0x3c2d2
.4byte 0xe0ff8f9b # addiw x31, x31, -497
.4byte 0x01fbebb3 # or x23, x23, x31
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
.4byte 0x01fbcbb3 # xor x23, x23, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fbcbb3 # xor x23, x23, x31 (restore original value after five dependent divides by 3)
.4byte 0x0573b823 # sd x23, 80(x7) (delayed-data sd via VA_NEG)
.4byte 0x0502bc03 # ld x24, 80(x5) (immediate ld via VA1)
# 5. 4 KiB leaf VA_4K <-> 2 MiB megapage VA_MEGA alias over PA_MEGA
.4byte 0x31416a37 # lui x20, 0x31416
.4byte 0x926a0a1b # addiw x20, x20, -1754
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x53589fb7 # lui x31, 0x53589
.4byte 0x793f8f9b # addiw x31, x31, 1939
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x01443023 # sd x20, 0(x8) (sd via 4 KiB VA_4K)
.4byte 0x0004ba83 # ld x21, 0(x9) (immediate ld via 2 MiB VA_MEGA)
.4byte 0x27183b37 # lui x22, 0x27183
.4byte 0x818b0b1b # addiw x22, x22, -2024
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x28459fb7 # lui x31, 0x28459
.4byte 0x045f8f9b # addiw x31, x31, 69
.4byte 0x01fb6b33 # or x22, x22, x31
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
.4byte 0x01fb4b33 # xor x22, x22, x31
.4byte 0xfff00f93 # addi x31, x0, -1
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x022fdfb3 # divu x31, x31, x2
.4byte 0x01fb4b33 # xor x22, x22, x31 (restore original value after five dependent divides by 3)
.4byte 0x0164b023 # sd x22, 0(x9) (delayed-data sd via 2 MiB VA_MEGA)
.4byte 0x00043b83 # ld x23, 0(x8) (immediate ld via 4 KiB VA_4K)
.4byte 0x0144a223 # sw x20, 4(x9) (partial sw via 2 MiB VA_MEGA)
.4byte 0x00043c03 # ld x24, 0(x8) (merged ld via 4 KiB VA_4K)
# 6. Cross-ASID alias without SFENCE.VMA
.4byte 0xabcdfa37 # lui x20, 0xabcdf
.4byte 0xf01a0a1b # addiw x20, x20, -255
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x23456fb7 # lui x31, 0x23456
.4byte 0x789f8f9b # addiw x31, x31, 1929
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0742b023 # sd x20, 96(x5) (sd via VA1 in ASID 1)
.4byte 0x18069073 # csrw satp, x13
.4byte 0x06073a83 # ld x21, 96(x14) (ld via VA_ASID2 in ASID 2 (no fence))
.4byte 0x98765b37 # lui x22, 0x98765
.4byte 0x432b0b1b # addiw x22, x22, 1074
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x10feefb7 # lui x31, 0x10fee
.4byte 0xcbaf8f9b # addiw x31, x31, -838
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x07673023 # sd x22, 96(x14) (sd via VA_ASID2 in ASID 2)
.4byte 0x18061073 # csrw satp, x12
.4byte 0x06033b83 # ld x23, 96(x6) (ld via VA2 in ASID 1 (no fence))
# 7. Low-BRAM (uncached) VA alias: VA_BRAM1 <-> VA_BRAM2
.4byte 0x5a5aaa37 # lui x20, 0x5a5aa
.4byte 0x5a5a0a1b # addiw x20, x20, 1445
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x1234afb7 # lui x31, 0x1234a
.4byte 0x876f8f9b # addiw x31, x31, -1930
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0147b023 # sd x20, 0(x15) (sd via VA_BRAM1)
.4byte 0x00083a83 # ld x21, 0(x16) (immediate ld via VA_BRAM2)
.4byte 0x01482223 # sw x20, 4(x16) (sw +4 via VA_BRAM2)
.4byte 0x0007bb03 # ld x22, 0(x15) (ld via VA_BRAM1)
# 8. S-mode VA1 <-> U-mode VA_U alias over PA_SHARED
.4byte 0x0d15fa37 # lui x20, 0xd15f
.4byte 0xa5ea0a1b # addiw x20, x20, -1442
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xcafeffb7 # lui x31, 0xcafef
.4byte 0x00df8f9b # addiw x31, x31, 13
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0742b823 # sd x20, 112(x5) (S-mode sd via VA1)
.4byte 0x00000073 # ecall
.4byte 0x34202af3 # csrr x21, mcause
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x34159073 # csrw mepc, x11
.4byte 0x30200073 # mret (-> U)
.4byte 0x07053b03 # ld x22, 112(x10) (U-mode ld via VA_U (sees S-mode store))
.4byte 0xf00ddbb7 # lui x23, 0xf00dd
.4byte 0xafeb8b9b # addiw x23, x23, -1282
.4byte 0x020b9b93 # slli x23, x23, 32
.4byte 0x5ea51fb7 # lui x31, 0x5ea51
.4byte 0x50df8f9b # addiw x31, x31, 1293
.4byte 0x01fbebb3 # or x23, x23, x31
.4byte 0x07753823 # sd x23, 112(x10) (U-mode sd via VA_U)
.4byte 0x00000073 # ecall
.4byte 0x34202c73 # csrr x24, mcause
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
.4byte 0x07033c83 # ld x25, 112(x6) (S-mode ld via VA2 (sees U-mode store))
