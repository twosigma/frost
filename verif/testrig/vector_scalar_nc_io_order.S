# Scalar NC and IO memory operations immediately follow retired cached vector stores.
# Sv39 maps VA 0 to DDR 0x80010000, VA 0x1000 to NC shadow RAM 0x40000000,
# and VA 0x2000 to IO shadow RAM 0x40001000. DDR-alias transport is checked by
# the production LQ/SQ boundary tests; the TestRIG fixture has no DDR alias.
# Only setup has SFENCE.VMA. Every tested store has scalar value readbacks.
.noshrink
.4byte 0x800010b7  # lui x1, 0x80001
.4byte 0x02009093  # slli x1, x1, 32
.4byte 0x0200d093  # srli x1, x1, 32
.4byte 0x20001137  # lui x2, 0x20001
.4byte 0x80110113  # addi x2, x2, -2047
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x800020b7  # lui x1, 0x80002
.4byte 0x02009093  # slli x1, x1, 32
.4byte 0x0200d093  # srli x1, x1, 32
.4byte 0x20001137  # lui x2, 0x20001
.4byte 0xc0110113  # addi x2, x2, -1023
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x800030b7  # lui x1, 0x80003
.4byte 0x02009093  # slli x1, x1, 32
.4byte 0x0200d093  # srli x1, x1, 32
.4byte 0x20004137  # lui x2, 0x20004
.4byte 0x0c710113  # addi x2, x2, 199
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x10000137  # lui x2, 0x10000
.4byte 0x0c710113  # addi x2, x2, 199
.4byte 0x00100193  # addi x3, x0, 1
.4byte 0x03d19193  # slli x3, x3, 61
.4byte 0x00316133  # or x2, x2, x3
.4byte 0x0020b423  # sd x2, 8(x1)
.4byte 0x10000137  # lui x2, 0x10000
.4byte 0x4c710113  # addi x2, x2, 1223
.4byte 0x00200193  # addi x3, x0, 2
.4byte 0x03d19193  # slli x3, x3, 61
.4byte 0x00316133  # or x2, x2, x3
.4byte 0x0020b823  # sd x2, 16(x1)
.4byte 0x400000b7  # lui x1, 0x40000
.4byte 0x12300113  # addi x2, x0, 291
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x400010b7  # lui x1, 0x40001
.4byte 0x23400113  # addi x2, x0, 564
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x00100113  # addi x2, x0, 1
.4byte 0x03e11113  # slli x2, x2, 62
.4byte 0x30a11073  # csrw 0x30a, x2
.4byte 0x00080137  # lui x2, 0x80
.4byte 0x00110113  # addi x2, x2, 1
.4byte 0x00100193  # addi x3, x0, 1
.4byte 0x03f19193  # slli x3, x3, 63
.4byte 0x00316133  # or x2, x2, x3
.4byte 0x18011073  # csrw 0x180, x2
.4byte 0x12000073  # sfence.vma
.4byte 0x00021137  # lui x2, 0x21
.4byte 0xe0010113  # addi x2, x2, -512
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0x00000413  # addi x8, x0, 0
.4byte 0x000014b7  # lui x9, 0x1
.4byte 0x00002937  # lui x18, 0x2
.4byte 0x0004b503  # ld x10, 0(x9)
.assert trap == 0 "warm NC mapping retires"
.assert rd_addr == 10 "warm NC mapping writes x10"
.assert rd_wdata == 0x123 "warm NC mapping"
.4byte 0x00093503  # ld x10, 0(x18)
.assert trap == 0 "warm IO mapping retires"
.assert rd_addr == 10 "warm IO mapping writes x10"
.assert rd_wdata == 0x234 "warm IO mapping"
.4byte 0xc1027657  # vsetivli a2, 4, e32, m1, tu, mu
.4byte 0x05500313  # addi x6, x0, 85
.4byte 0x5e034457  # vmv.v.x v8, t1
.4byte 0x34500593  # addi x11, x0, 837
.4byte 0x45600613  # addi x12, x0, 1110
# NC load: no fence or CSR write between vector retirement and the scalar operation.
.4byte 0x00000413  # addi x8, x0, 0
.4byte 0x02046427  # vse32.v v8, (s0)
.assert trap == 0 "cached vector store before NC load retires"
.4byte 0x0004b503  # ld x10, 0(x9)
.assert trap == 0 "NC load readback retires"
.assert rd_addr == 10 "NC load readback writes x10"
.assert rd_wdata == 0x123 "NC load readback"
.4byte 0x00046503  # lwu x10, 0(x8)
.assert trap == 0 "NC load vector word 0 retires"
.assert rd_addr == 10 "NC load vector word 0 writes x10"
.assert rd_wdata == 0x55 "NC load vector word 0"
.4byte 0x00446503  # lwu x10, 4(x8)
.assert trap == 0 "NC load vector word 1 retires"
.assert rd_addr == 10 "NC load vector word 1 writes x10"
.assert rd_wdata == 0x55 "NC load vector word 1"
.4byte 0x00846503  # lwu x10, 8(x8)
.assert trap == 0 "NC load vector word 2 retires"
.assert rd_addr == 10 "NC load vector word 2 writes x10"
.assert rd_wdata == 0x55 "NC load vector word 2"
.4byte 0x00c46503  # lwu x10, 12(x8)
.assert trap == 0 "NC load vector word 3 retires"
.assert rd_addr == 10 "NC load vector word 3 writes x10"
.assert rd_wdata == 0x55 "NC load vector word 3"
# NC store: no fence or CSR write between vector retirement and the scalar operation.
.4byte 0x10000413  # addi x8, x0, 256
.4byte 0x02046427  # vse32.v v8, (s0)
.assert trap == 0 "cached vector store before NC store retires"
.4byte 0x00b4b023  # sd x11, 0(x9)
.assert trap == 0 "NC store retires"
.4byte 0x0004b503  # ld x10, 0(x9)
.assert trap == 0 "NC store readback retires"
.assert rd_addr == 10 "NC store readback writes x10"
.assert rd_wdata == 0x345 "NC store readback"
.4byte 0x00046503  # lwu x10, 0(x8)
.assert trap == 0 "NC store vector word 0 retires"
.assert rd_addr == 10 "NC store vector word 0 writes x10"
.assert rd_wdata == 0x55 "NC store vector word 0"
.4byte 0x00446503  # lwu x10, 4(x8)
.assert trap == 0 "NC store vector word 1 retires"
.assert rd_addr == 10 "NC store vector word 1 writes x10"
.assert rd_wdata == 0x55 "NC store vector word 1"
.4byte 0x00846503  # lwu x10, 8(x8)
.assert trap == 0 "NC store vector word 2 retires"
.assert rd_addr == 10 "NC store vector word 2 writes x10"
.assert rd_wdata == 0x55 "NC store vector word 2"
.4byte 0x00c46503  # lwu x10, 12(x8)
.assert trap == 0 "NC store vector word 3 retires"
.assert rd_addr == 10 "NC store vector word 3 writes x10"
.assert rd_wdata == 0x55 "NC store vector word 3"
# IO load: no fence or CSR write between vector retirement and the scalar operation.
.4byte 0x20000413  # addi x8, x0, 512
.4byte 0x02046427  # vse32.v v8, (s0)
.assert trap == 0 "cached vector store before IO load retires"
.4byte 0x00093503  # ld x10, 0(x18)
.assert trap == 0 "IO load readback retires"
.assert rd_addr == 10 "IO load readback writes x10"
.assert rd_wdata == 0x234 "IO load readback"
.4byte 0x00046503  # lwu x10, 0(x8)
.assert trap == 0 "IO load vector word 0 retires"
.assert rd_addr == 10 "IO load vector word 0 writes x10"
.assert rd_wdata == 0x55 "IO load vector word 0"
.4byte 0x00446503  # lwu x10, 4(x8)
.assert trap == 0 "IO load vector word 1 retires"
.assert rd_addr == 10 "IO load vector word 1 writes x10"
.assert rd_wdata == 0x55 "IO load vector word 1"
.4byte 0x00846503  # lwu x10, 8(x8)
.assert trap == 0 "IO load vector word 2 retires"
.assert rd_addr == 10 "IO load vector word 2 writes x10"
.assert rd_wdata == 0x55 "IO load vector word 2"
.4byte 0x00c46503  # lwu x10, 12(x8)
.assert trap == 0 "IO load vector word 3 retires"
.assert rd_addr == 10 "IO load vector word 3 writes x10"
.assert rd_wdata == 0x55 "IO load vector word 3"
# IO store: no fence or CSR write between vector retirement and the scalar operation.
.4byte 0x30000413  # addi x8, x0, 768
.4byte 0x02046427  # vse32.v v8, (s0)
.assert trap == 0 "cached vector store before IO store retires"
.4byte 0x00c93023  # sd x12, 0(x18)
.assert trap == 0 "IO store retires"
.4byte 0x00093503  # ld x10, 0(x18)
.assert trap == 0 "IO store readback retires"
.assert rd_addr == 10 "IO store readback writes x10"
.assert rd_wdata == 0x456 "IO store readback"
.4byte 0x00046503  # lwu x10, 0(x8)
.assert trap == 0 "IO store vector word 0 retires"
.assert rd_addr == 10 "IO store vector word 0 writes x10"
.assert rd_wdata == 0x55 "IO store vector word 0"
.4byte 0x00446503  # lwu x10, 4(x8)
.assert trap == 0 "IO store vector word 1 retires"
.assert rd_addr == 10 "IO store vector word 1 writes x10"
.assert rd_wdata == 0x55 "IO store vector word 1"
.4byte 0x00846503  # lwu x10, 8(x8)
.assert trap == 0 "IO store vector word 2 retires"
.assert rd_addr == 10 "IO store vector word 2 writes x10"
.assert rd_wdata == 0x55 "IO store vector word 2"
.4byte 0x00c46503  # lwu x10, 12(x8)
.assert trap == 0 "IO store vector word 3 retires"
.assert rd_addr == 10 "IO store vector word 3 writes x10"
.assert rd_wdata == 0x55 "IO store vector word 3"
