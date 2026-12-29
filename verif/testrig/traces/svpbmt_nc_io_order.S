# Directed TestRIG gap trace 3: Scalar Svpbmt NC and IO pages accessed after
# cached stores to the same physical memory, where the spec orders them.
# Maps the same DDR 4 KiB page, 2 MiB megapage, 1 GiB gigapage, and low-BRAM
# page as PMA (cached), NC, and IO under menvcfg.PBMTE=1. Orders cached
# stores to NC/IO loads and stores with fence iorw,iorw + cbo.flush/cbo.clean
# + fence iorw,iorw across M (MPRV=S), S, and U modes, all four 64-bit lanes
# of both 32-byte sectors, signed and unsigned sub-word widths, delayed-data
# stores, and CMO via PMA vs NC/IO alias VAs.
.noshrink
# Setup constants and Sv39 tables with 4 KiB, 2 MiB, and 1 GiB PMA/NC/IO aliases
.4byte 0x10000093 # addi x1, x0, 256
.4byte 0x00300113 # addi x2, x0, 3
.4byte 0x000021b7 # lui x3, 0x2
.4byte 0x8001819b # addiw x3, x3, -2048
.4byte 0x00001237 # lui x4, 0x1
.4byte 0x8002021b # addiw x4, x4, -2048
.4byte 0x800002b7 # lui x5, 0x80000
.4byte 0x02029293 # slli x5, x5, 32
.4byte 0x0202d293 # srli x5, x5, 32
.4byte 0x80001337 # lui x6, 0x80001
.4byte 0x02031313 # slli x6, x6, 32
.4byte 0x02035313 # srli x6, x6, 32
.4byte 0x800023b7 # lui x7, 0x80002
.4byte 0x02039393 # slli x7, x7, 32
.4byte 0x0203d393 # srli x7, x7, 32
.4byte 0x80003437 # lui x8, 0x80003
.4byte 0x02041413 # slli x8, x8, 32
.4byte 0x02045413 # srli x8, x8, 32
.4byte 0x800044b7 # lui x9, 0x80004
.4byte 0x02049493 # slli x9, x9, 32
.4byte 0x0204d493 # srli x9, x9, 32
.4byte 0x80005537 # lui x10, 0x80005
.4byte 0x02051513 # slli x10, x10, 32
.4byte 0x02055513 # srli x10, x10, 32
.4byte 0x800085b7 # lui x11, 0x80008
.4byte 0x02059593 # slli x11, x11, 32
.4byte 0x0205d593 # srli x11, x11, 32
.4byte 0x80200637 # lui x12, 0x80200
.4byte 0x02061613 # slli x12, x12, 32
.4byte 0x02065613 # srli x12, x12, 32
.4byte 0x804006b7 # lui x13, 0x80400
.4byte 0x02069693 # slli x13, x13, 32
.4byte 0x0206d693 # srli x13, x13, 32
.4byte 0x80600737 # lui x14, 0x80600
.4byte 0x02071713 # slli x14, x14, 32
.4byte 0x02075713 # srli x14, x14, 32
.4byte 0x800067b7 # lui x15, 0x80006
.4byte 0x02079793 # slli x15, x15, 32
.4byte 0x0207d793 # srli x15, x15, 32
.4byte 0x80007837 # lui x16, 0x80007
.4byte 0x02081813 # slli x16, x16, 32
.4byte 0x02085813 # srli x16, x16, 32
.4byte 0x800098b7 # lui x17, 0x80009
.4byte 0x02089893 # slli x17, x17, 32
.4byte 0x0208d893 # srli x17, x17, 32
.4byte 0x80010937 # lui x18, 0x80010
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x02095913 # srli x18, x18, 32
.4byte 0x0cf00993 # addi x19, x0, 207
.4byte 0x01393023 # sd x19, 0(x18) (root[0]: low BRAM S-mode gigapage)
.4byte 0x200049b7 # lui x19, 0x20004
.4byte 0x4019899b # addiw x19, x19, 1025
.4byte 0x01393823 # sd x19, 16(x18) (root[2] -> l1)
.4byte 0x200009b7 # lui x19, 0x20000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20000fb7 # lui x31, 0x20000
.4byte 0x0c7f8f9b # addiw x31, x31, 199
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x01393c23 # sd x19, 24(x18) (root[3]: 1 GiB gigapage NC -> 0x8000_0000)
.4byte 0x400009b7 # lui x19, 0x40000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20000fb7 # lui x31, 0x20000
.4byte 0x0c7f8f9b # addiw x31, x31, 199
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x03393023 # sd x19, 32(x18) (root[4]: 1 GiB gigapage IO -> 0x8000_0000)
.4byte 0x80011937 # lui x18, 0x80011
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x02095913 # srli x18, x18, 32
.4byte 0x200059b7 # lui x19, 0x20005
.4byte 0x8019899b # addiw x19, x19, -2047
.4byte 0x01393023 # sd x19, 0(x18) (l1[0] -> l0)
.4byte 0x200809b7 # lui x19, 0x20080
.4byte 0x0c79899b # addiw x19, x19, 199
.4byte 0x01393423 # sd x19, 8(x18) (l1[1]: 2 MiB PMA)
.4byte 0x200009b7 # lui x19, 0x20000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20080fb7 # lui x31, 0x20080
.4byte 0x0c7f8f9b # addiw x31, x31, 199
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x01393823 # sd x19, 16(x18) (l1[2]: 2 MiB NC)
.4byte 0x400009b7 # lui x19, 0x40000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20080fb7 # lui x31, 0x20080
.4byte 0x0c7f8f9b # addiw x31, x31, 199
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x01393c23 # sd x19, 24(x18) (l1[3]: 2 MiB IO)
.4byte 0x80012937 # lui x18, 0x80012
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x02095913 # srli x18, x18, 32
.4byte 0x200029b7 # lui x19, 0x20002
.4byte 0x8c79899b # addiw x19, x19, -1849
.4byte 0x01393023 # sd x19, 0(x18) (l0[0]: VA_PMA)
.4byte 0x200009b7 # lui x19, 0x20000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20002fb7 # lui x31, 0x20002
.4byte 0x8c7f8f9b # addiw x31, x31, -1849
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x01393423 # sd x19, 8(x18) (l0[1]: VA_NC)
.4byte 0x400009b7 # lui x19, 0x40000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20002fb7 # lui x31, 0x20002
.4byte 0x8c7f8f9b # addiw x31, x31, -1849
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x01393823 # sd x19, 16(x18) (l0[2]: VA_IO)
.4byte 0x200029b7 # lui x19, 0x20002
.4byte 0x8d79899b # addiw x19, x19, -1833
.4byte 0x01393c23 # sd x19, 24(x18) (l0[3]: VA_U_PMA)
.4byte 0x200009b7 # lui x19, 0x20000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20002fb7 # lui x31, 0x20002
.4byte 0x8d7f8f9b # addiw x31, x31, -1833
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x03393023 # sd x19, 32(x18) (l0[4]: VA_U_NC)
.4byte 0x400009b7 # lui x19, 0x40000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x20002fb7 # lui x31, 0x20002
.4byte 0x8d7f8f9b # addiw x31, x31, -1833
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x03393423 # sd x19, 40(x18) (l0[5]: VA_U_IO)
.4byte 0x000019b7 # lui x19, 0x1
.4byte 0x4c79899b # addiw x19, x19, 1223
.4byte 0x03393823 # sd x19, 48(x18) (l0[6]: VA_BRAM_PMA)
.4byte 0x200009b7 # lui x19, 0x20000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x00001fb7 # lui x31, 0x1
.4byte 0x4c7f8f9b # addiw x31, x31, 1223
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x03393c23 # sd x19, 56(x18) (l0[7]: VA_BRAM_NC)
.4byte 0x200029b7 # lui x19, 0x20002
.4byte 0x0db9899b # addiw x19, x19, 219
.4byte 0x05393023 # sd x19, 64(x18) (l0[8]: VA_UCODE)
.4byte 0x400009b7 # lui x19, 0x40000
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x00001fb7 # lui x31, 0x1
.4byte 0x4c7f8f9b # addiw x31, x31, 1223
.4byte 0x01f9e9b3 # or x19, x19, x31
.4byte 0x05393423 # sd x19, 72(x18) (l0[9]: VA_BRAM_IO)
.4byte 0x30509073 # csrw mtvec, x1
.4byte 0x30201073 # csrw medeleg, x0
.4byte 0x40000937 # lui x18, 0x40000
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x07000f93 # addi x31, x0, 112
.4byte 0x01f96933 # or x18, x18, x31
.4byte 0x30a91073 # csrw menvcfg, x18
.4byte 0x07000913 # addi x18, x0, 112
.4byte 0x10a91073 # csrw senvcfg, x18
.4byte 0x80001937 # lui x18, 0x80001
.4byte 0x02091913 # slli x18, x18, 32
.4byte 0x00080fb7 # lui x31, 0x80
.4byte 0x010f8f9b # addiw x31, x31, 16
.4byte 0x01f96933 # or x18, x18, x31
.4byte 0x18091073 # csrw satp, x18
.4byte 0x12000073 # sfence.vma x0, x0 (order tables and PBMTE)
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x30022073 # csrs mstatus, x4
.4byte 0x34109073 # csrw mepc, x1
.4byte 0x30200073 # mret (-> S)
# 1a. S-mode cached PMA stores (both 32B sectors) -> fence + cbo.flush(PMA) + fence -> signed/unsigned NC & IO loads
.4byte 0x81828a37 # lui x20, 0x81828
.4byte 0x384a0a1b # addiw x20, x20, 900
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x85868fb7 # lui x31, 0x85868
.4byte 0x788f8f9b # addiw x31, x31, 1928
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x99aacab7 # lui x21, 0x99aac
.4byte 0xbcca8a9b # addiw x21, x21, -1076
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xddef0fb7 # lui x31, 0xddef0
.4byte 0xf01f8f9b # addiw x31, x31, -255
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0142b023 # sd x20, 0(x5) (PMA sd sector 0 lane 0 (+0))
.4byte 0x0352b423 # sd x21, 40(x5) (PMA sd sector 1 lane 1 (+40))
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0022a00f # cbo.flush (x5) (flush 64B line via PMA VA)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x00033b03 # ld x22, 0(x6) (NC ld +0)
.4byte 0x02833b83 # ld x23, 40(x6) (NC ld +40)
.4byte 0x00330c03 # lb x24, 3(x6) (NC signed lb +3)
.4byte 0x00334c83 # lbu x25, 3(x6) (NC lbu +3)
.4byte 0x02a31d03 # lh x26, 42(x6) (NC signed lh +42)
.4byte 0x02c32d83 # lw x27, 44(x6) (NC signed lw +44)
.4byte 0x0003be03 # ld x28, 0(x7) (IO ld +0)
.4byte 0x0283be83 # ld x29, 40(x7) (IO ld +40)
.4byte 0x00738f03 # lb x30, 7(x7) (IO signed lb +7)
.4byte 0x02e3dc03 # lhu x24, 46(x7) (IO lhu +46)
.4byte 0x02c3ec83 # lwu x25, 44(x7) (IO lwu +44)
# 1b. Delayed-data cached PMA store -> fence + cbo.clean(PMA) + fence -> NC & IO loads
.4byte 0xdeadca37 # lui x20, 0xdeadc
.4byte 0xeefa0a1b # addiw x20, x20, -273
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xcafecfb7 # lui x31, 0xcafec
.4byte 0xabef8f9b # addiw x31, x31, -1346
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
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
.4byte 0x0142b423 # sd x20, 8(x5) (delayed PMA sd +8)
.4byte 0x0330000f # fence rw, rw
.4byte 0x0012a00f # cbo.clean (x5) (clean 64B line via PMA VA)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x00833b03 # ld x22, 8(x6) (NC ld +8 after cbo.clean)
.4byte 0x0083bb83 # ld x23, 8(x7) (IO ld +8 after cbo.clean)
# 1c. Cached PMA sub-word stores -> fence + cbo.flush via NC/IO alias VA + fence -> NC & IO loads
.4byte 0xa1b2ca37 # lui x20, 0xa1b2c
.4byte 0x3d4a0a1b # addiw x20, x20, 980
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0xe5f60fb7 # lui x31, 0xe5f60
.4byte 0x718f8f9b # addiw x31, x31, 1816
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0142a823 # sw x20, 16(x5) (PMA sw +16)
.4byte 0x01429a23 # sh x20, 20(x5) (PMA sh +20)
.4byte 0x01428b23 # sb x20, 22(x5) (PMA sb +22)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0023200f # cbo.flush (x6) (flush 64B line via NC VA)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x01033b03 # ld x22, 16(x6) (NC ld +16)
.4byte 0x0103bb83 # ld x23, 16(x7) (IO ld +16)
.4byte 0x55443ab7 # lui x21, 0x55443
.4byte 0x322a8a9b # addiw x21, x21, 802
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x11010fb7 # lui x31, 0x11010
.4byte 0xfeef8f9b # addiw x31, x31, -18
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0152bc23 # sd x21, 24(x5) (PMA sd +24)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0023a00f # cbo.flush (x7) (flush 64B line via IO VA)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0183bc03 # ld x24, 24(x7) (IO ld +24)
.4byte 0x01833c83 # ld x25, 24(x6) (NC ld +24)
# 2a. Cached store -> flush -> NC stores across all 4 AXI lanes (+64,+72,+80,+88,+120) -> flush -> PMA loads
.4byte 0x01020a37 # lui x20, 0x1020
.4byte 0x304a0a1b # addiw x20, x20, 772
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x05060fb7 # lui x31, 0x5060
.4byte 0x708f8f9b # addiw x31, x31, 1800
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0542b023 # sd x20, 64(x5) (PMA sd +64)
.4byte 0x0542b423 # sd x20, 72(x5) (PMA sd +72)
.4byte 0x0542b823 # sd x20, 80(x5) (PMA sd +80)
.4byte 0x0542bc23 # sd x20, 88(x5) (PMA sd +88)
.4byte 0x0742bc23 # sd x20, 120(x5) (PMA sd +120)
.4byte 0x04028913 # addi x18, x5, 64
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029200f # cbo.flush (x18) (flush line +64)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0xf0e1dab7 # lui x21, 0xf0e1d
.4byte 0x2c3a8a9b # addiw x21, x21, 707
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xb4a59fb7 # lui x31, 0xb4a59
.4byte 0x687f8f9b # addiw x31, x31, 1671
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x12345b37 # lui x22, 0x12345
.4byte 0x678b0b1b # addiw x22, x22, 1656
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0x9abcefb7 # lui x31, 0x9abce
.4byte 0xef0f8f9b # addiw x31, x31, -272
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x05533023 # sd x21, 64(x6) (NC sd lane 0 (+64))
.4byte 0x05632623 # sw x22, 76(x6) (NC sw lane 1 (+76))
.4byte 0x05631923 # sh x22, 82(x6) (NC sh lane 2 (+82))
.4byte 0x05630fa3 # sb x22, 95(x6) (NC sb lane 3 (+95))
.4byte 0x07633c23 # sd x22, 120(x6) (NC sd sector 1 lane 3 (+120))
.4byte 0x04033b83 # ld x23, 64(x6) (NC ld +64)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0483bc03 # ld x24, 72(x7) (IO ld +72 after NC sw)
.4byte 0x0503bc83 # ld x25, 80(x7) (IO ld +80 after NC sh)
.4byte 0x0583bd03 # ld x26, 88(x7) (IO ld +88 after NC sb)
.4byte 0x0783bd83 # ld x27, 120(x7) (IO ld +120 after NC sd)
.4byte 0x0029200f # cbo.flush (x18) (flush before cached PMA reads)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0402be03 # ld x28, 64(x5) (PMA ld +64)
.4byte 0x0482be83 # ld x29, 72(x5) (PMA ld +72)
.4byte 0x0502bf03 # ld x30, 80(x5) (PMA ld +80)
.4byte 0x0582bc03 # ld x24, 88(x5) (PMA ld +88)
.4byte 0x0782bc83 # ld x25, 120(x5) (PMA ld +120)
# 2b. Cached store -> flush -> IO stores across all 4 AXI lanes (+128,+136,+144,+152,+184) -> flush -> PMA loads
.4byte 0x10203a37 # lui x20, 0x10203
.4byte 0x040a0a1b # addiw x20, x20, 64
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x50607fb7 # lui x31, 0x50607
.4byte 0x080f8f9b # addiw x31, x31, 128
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0942b023 # sd x20, 128(x5) (PMA sd +128)
.4byte 0x0942b423 # sd x20, 136(x5) (PMA sd +136)
.4byte 0x0942b823 # sd x20, 144(x5) (PMA sd +144)
.4byte 0x0942bc23 # sd x20, 152(x5) (PMA sd +152)
.4byte 0x0b42bc23 # sd x20, 184(x5) (PMA sd +184)
.4byte 0x08028913 # addi x18, x5, 128
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029200f # cbo.flush (x18) (flush line +128)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x80706ab7 # lui x21, 0x80706
.4byte 0x050a8a9b # addiw x21, x21, 80
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x40302fb7 # lui x31, 0x40302
.4byte 0x010f8f9b # addiw x31, x31, 16
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0xcafecb37 # lui x22, 0xcafec
.4byte 0xabeb0b1b # addiw x22, x22, -1346
.4byte 0x020b1b13 # slli x22, x22, 32
.4byte 0xabcdffb7 # lui x31, 0xabcdf
.4byte 0xf99f8f9b # addiw x31, x31, -103
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fb6b33 # or x22, x22, x31
.4byte 0x0953b023 # sd x21, 128(x7) (IO sd lane 0 (+128))
.4byte 0x0963a423 # sw x22, 136(x7) (IO sw lane 1 (+136))
.4byte 0x09639b23 # sh x22, 150(x7) (IO sh lane 2 (+150))
.4byte 0x09638da3 # sb x22, 155(x7) (IO sb lane 3 (+155))
.4byte 0x0b63bc23 # sd x22, 184(x7) (IO sd sector 1 lane 3 (+184))
.4byte 0x0803bb83 # ld x23, 128(x7) (IO ld +128)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x08833c03 # ld x24, 136(x6) (NC ld +136 after IO sw)
.4byte 0x09033c83 # ld x25, 144(x6) (NC ld +144 after IO sh)
.4byte 0x09833d03 # ld x26, 152(x6) (NC ld +152 after IO sb)
.4byte 0x0b833d83 # ld x27, 184(x6) (NC ld +184 after IO sd)
.4byte 0x0029200f # cbo.flush (x18) (flush before cached PMA reads)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0802be03 # ld x28, 128(x5) (PMA ld +128)
.4byte 0x0882be83 # ld x29, 136(x5) (PMA ld +136)
.4byte 0x0902bf03 # ld x30, 144(x5) (PMA ld +144)
.4byte 0x0982bc03 # ld x24, 152(x5) (PMA ld +152)
.4byte 0x0b82bc83 # ld x25, 184(x5) (PMA ld +184)
# 3a. 2 MiB superpage: cached PMA store -> fence + cbo.flush + fence -> NC & IO loads/stores
.4byte 0x77665a37 # lui x20, 0x77665
.4byte 0x544a0a1b # addiw x20, x20, 1348
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x33221fb7 # lui x31, 0x33221
.4byte 0x100f8f9b # addiw x31, x31, 256
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x01463023 # sd x20, 0(x12) (2 MiB PMA sd)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0026200f # cbo.flush (x12) (flush 2 MiB line)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0006bb03 # ld x22, 0(x13) (2 MiB NC ld)
.4byte 0x00073b83 # ld x23, 0(x14) (2 MiB IO ld)
.4byte 0x00112ab7 # lui x21, 0x112
.4byte 0x233a8a9b # addiw x21, x21, 563
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x44556fb7 # lui x31, 0x44556
.4byte 0x677f8f9b # addiw x31, x31, 1655
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x01573423 # sd x21, 8(x14) (2 MiB IO sd +8)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0026200f # cbo.flush (x12) (flush before PMA read)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x00863c03 # ld x24, 8(x12) (2 MiB PMA ld +8)
# 3b. 1 GiB gigapage: cached PMA store to PA_4K+320 -> fence + cbo.flush + fence -> 1 GiB NC & IO
.4byte 0x01030a37 # lui x20, 0x1030
.4byte 0x507a0a1b # addiw x20, x20, 1287
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x090b1fb7 # lui x31, 0x90b1
.4byte 0xd0ff8f9b # addiw x31, x31, -753
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x1542b023 # sd x20, 320(x5) (PMA sd to PA_4K+320 (0x8000_6140))
.4byte 0x14028913 # addi x18, x5, 320
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029200f # cbo.flush (x18) (flush PA_4K+320)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0xc00069b7 # lui x19, 0xc0006
.4byte 0x1409899b # addiw x19, x19, 320
.4byte 0x02099993 # slli x19, x19, 32
.4byte 0x0209d993 # srli x19, x19, 32
.4byte 0x00100a93 # addi x21, x0, 1
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x00006fb7 # lui x31, 0x6
.4byte 0x140f8f9b # addiw x31, x31, 320
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0009bb03 # ld x22, 0(x19) (1 GiB NC ld at PA 0x8000_6140)
.4byte 0x000abb83 # ld x23, 0(x21) (1 GiB IO ld at PA 0x8000_6140)
.4byte 0xf0e0dc37 # lui x24, 0xf0e0d
.4byte 0x0c0c0c1b # addiw x24, x24, 192
.4byte 0x020c1c13 # slli x24, x24, 32
.4byte 0xb0a09fb7 # lui x31, 0xb0a09
.4byte 0x080f8f9b # addiw x31, x31, 128
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01fc6c33 # or x24, x24, x31
.4byte 0x0189b423 # sd x24, 8(x19) (1 GiB NC sd at PA 0x8000_6148)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029200f # cbo.flush (x18) (flush before PMA read)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x1482bc83 # ld x25, 328(x5) (PMA ld at PA 0x8000_6148 sees 1 GiB NC store)
# 4. Low BRAM PMA -> NC & IO ordered by fence iorw, iorw
.4byte 0x2468ba37 # lui x20, 0x2468b
.4byte 0xce0a0a1b # addiw x20, x20, -800
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x1357afb7 # lui x31, 0x1357a
.4byte 0xbdff8f9b # addiw x31, x31, -1057
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0147b023 # sd x20, 0(x15) (BRAM PMA sd)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x00083b03 # ld x22, 0(x16) (BRAM NC ld)
.4byte 0x0008bb83 # ld x23, 0(x17) (BRAM IO ld)
.4byte 0xfdb97ab7 # lui x21, 0xfdb97
.4byte 0x531a8a9b # addiw x21, x21, 1329
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0x0eca8fb7 # lui x31, 0xeca8
.4byte 0x642f8f9b # addiw x31, x31, 1602
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0158b423 # sd x21, 8(x17) (BRAM IO sd +8)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0087bc03 # ld x24, 8(x15) (BRAM PMA ld +8)
.4byte 0x00883c83 # ld x25, 8(x16) (BRAM NC ld +8)
# 5. M-mode MPRV=1 MPP=S: cached PMA store -> fence + cbo.flush + fence -> NC & IO
.4byte 0x00000073 # ecall
.4byte 0x34202af3 # csrr x21, mcause
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x00021937 # lui x18, 0x21
.4byte 0x8009091b # addiw x18, x18, -2048
.4byte 0x30092073 # csrs mstatus, x18
.4byte 0x1234ba37 # lui x20, 0x1234b
.4byte 0xbcda0a1b # addiw x20, x20, -1075
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x5678ffb7 # lui x31, 0x5678f
.4byte 0xf01f8f9b # addiw x31, x31, -255
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x0d42b023 # sd x20, 192(x5) (MPRV=S PMA sd +192)
.4byte 0x0c028993 # addi x19, x5, 192
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029a00f # cbo.flush (x19) (MPRV=S flush +192)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0c033b03 # ld x22, 192(x6) (MPRV=S NC ld +192)
.4byte 0x0c03bb83 # ld x23, 192(x7) (MPRV=S IO ld +192)
.4byte 0x87654ab7 # lui x21, 0x87654
.4byte 0x321a8a9b # addiw x21, x21, 801
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xfedccfb7 # lui x31, 0xfedcc
.4byte 0xa98f8f9b # addiw x31, x31, -1384
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x0d533023 # sd x21, 192(x6) (MPRV=S NC sd +192)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029a00f # cbo.flush (x19) (MPRV=S flush before PMA ld)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0c02bc03 # ld x24, 192(x5) (MPRV=S PMA ld +192)
.4byte 0x00020937 # lui x18, 0x20
.4byte 0x30093073 # csrc mstatus, x18
# 6. U-mode: cached PMA store -> fence + cbo.flush + fence -> NC & IO
.4byte 0x3001b073 # csrc mstatus, x3
.4byte 0x34159073 # csrw mepc, x11
.4byte 0x30200073 # mret (-> U)
.4byte 0x55aa3a37 # lui x20, 0x55aa3
.4byte 0x3cca0a1b # addiw x20, x20, 972
.4byte 0x020a1a13 # slli x20, x20, 32
.4byte 0x0f0fffb7 # lui x31, 0xf0ff
.4byte 0x0f0f8f9b # addiw x31, x31, 240
.4byte 0x01fa6a33 # or x20, x20, x31
.4byte 0x11443023 # sd x20, 256(x8) (U-mode PMA sd +256)
.4byte 0x10040993 # addi x19, x8, 256
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029a00f # cbo.flush (x19) (U-mode cbo.flush +256)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x1004bb03 # ld x22, 256(x9) (U-mode NC ld +256)
.4byte 0x10053b83 # ld x23, 256(x10) (U-mode IO ld +256)
.4byte 0xaa55dab7 # lui x21, 0xaa55d
.4byte 0xc33a8a9b # addiw x21, x21, -973
.4byte 0x020a9a93 # slli x21, x21, 32
.4byte 0xf0f01fb7 # lui x31, 0xf0f01
.4byte 0xf0ff8f9b # addiw x31, x31, -241
.4byte 0x020f9f93 # slli x31, x31, 32
.4byte 0x020fdf93 # srli x31, x31, 32
.4byte 0x01faeab3 # or x21, x21, x31
.4byte 0x11553023 # sd x21, 256(x10) (U-mode IO sd +256)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x0029a00f # cbo.flush (x19) (U-mode flush before PMA ld)
.4byte 0x0ff0000f # fence iorw, iorw
.4byte 0x10043c03 # ld x24, 256(x8) (U-mode PMA ld +256)
.4byte 0x00000073 # ecall
.4byte 0x34202cf3 # csrr x25, mcause
