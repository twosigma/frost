# A cached vector store makes an invalid leaf PTE valid; a translated vector
# load follows immediately, without SFENCE, a CSR write, or a drain fence.
# VA 0 maps the leaf-table page; VA 0x1000 initially has an invalid leaf.
# Independent/dependent arithmetic and cached-to-uncached fallback have
# architectural scalar signatures. Only initial setup contains SFENCE.VMA.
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
.4byte 0x20001137  # lui x2, 0x20001
.4byte 0xcc710113  # addi x2, x2, -825
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x0000b423  # sd x0, 8(x1)
.4byte 0x00008137  # lui x2, 0x8
.4byte 0x0c710113  # addi x2, x2, 199
.4byte 0x0020bc23  # sd x2, 24(x1)
.4byte 0x800100b7  # lui x1, 0x80010
.4byte 0x02009093  # slli x1, x1, 32
.4byte 0x0200d093  # srli x1, x1, 32
.4byte 0x12300113  # addi x2, x0, 291
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x000200b7  # lui x1, 0x20
.4byte 0x45600113  # addi x2, x0, 1110
.4byte 0x0020b023  # sd x2, 0(x1)
.4byte 0x60000113  # addi x2, x0, 1536
.4byte 0x30012073  # csrs 0x300, x2
.4byte 0xc180f657  # vsetivli a2, 1, e64, m1, tu, mu
.4byte 0x20004337  # lui x6, 0x20004
.4byte 0x0c730313  # addi x6, x6, 199
.4byte 0x5e034457  # vmv.v.x v8, t1
.4byte 0x01100313  # addi x6, x0, 17
.4byte 0x5e034557  # vmv.v.x v10, t1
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
.4byte 0x00800413  # addi x8, x0, 8
.4byte 0x000014b7  # lui x9, 0x1
.4byte 0x00003937  # lui x18, 0x3
.4byte 0x02047427  # vse64.v v8, (s0)
.assert trap == 0 "vector PTE store retires"
.4byte 0x0204f487  # vle64.v v9, (s1)
.assert trap == 0 "fresh translated vector load retires without a fence"
.4byte 0x00043503  # ld x10, 0(x8)
.assert trap == 0 "PTE store full-byte readback retires"
.assert rd_addr == 10 "PTE store full-byte readback writes x10"
.assert rd_wdata == 0x200040c7 "PTE store full-byte readback"
.4byte 0x02a3b5d7  # vadd.vi v11, v10, 7
.assert trap == 0 "independent arithmetic retires"
.4byte 0x0291b657  # vadd.vi v12, v9, 3
.assert trap == 0 "dependent arithmetic retires"
.4byte 0x42b02557  # vmv.x.s a0, v11
.assert trap == 0 "independent arithmetic value retires"
.assert rd_addr == 10 "independent arithmetic value writes x10"
.assert rd_wdata == 0x18 "independent arithmetic value"
.4byte 0x42c02557  # vmv.x.s a0, v12
.assert trap == 0 "translated load dependent value retires"
.assert rd_addr == 10 "translated load dependent value writes x10"
.assert rd_wdata == 0x126 "translated load dependent value"
.4byte 0x0204f487  # vle64.v v9, (s1)
.assert trap == 0 "cached load before fallback retires"
.4byte 0x02097687  # vle64.v v13, (s2)
.assert trap == 0 "uncached fallback retires after cached drain"
.4byte 0x42d02557  # vmv.x.s a0, v13
.assert trap == 0 "uncached fallback value retires"
.assert rd_addr == 10 "uncached fallback value writes x10"
.assert rd_wdata == 0x456 "uncached fallback value"
.4byte 0x42902557  # vmv.x.s a0, v9
.assert trap == 0 "older cached load preserved retires"
.assert rd_addr == 10 "older cached load preserved writes x10"
.assert rd_wdata == 0x123 "older cached load preserved"
