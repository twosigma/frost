# Retired vector memory operations that the memory unit may overlap, each
# with no fence before the next one: a load of the bytes a store just wrote
# into another register; a store over the bytes a load just read; two stores
# with different byte masks in one sector; a cached store followed at once
# by an uncached vector load and store; a cached store before a fence; and
# a cached store followed at once by an AMO and an LR/SC pair on its bytes.
# Every stored word has a scalar readback and every loaded word is stored
# again and read back.
.noshrink
.4byte 0x60000293  # addi t0, zero, 0x600
.4byte 0x3002a073  # csrs mstatus, t0
.4byte 0x40008437  # lui s0, 0x40008
.4byte 0x00141413  # slli s0, s0, 1
.4byte 0x000204b7  # lui s1, 0x20
.4byte 0xc1027657  # vsetivli a2, 4, e32, m1, tu, mu
.assert rd_wdata == 0x4 "four active lanes"
.4byte 0x01100313  # addi t1, zero, 0x11
.4byte 0x5e034457  # vmv.v.x v8, t1
.4byte 0x04400313  # addi t1, zero, 0x44
.4byte 0x5e0345d7  # vmv.v.x v11, t1
.4byte 0x05500313  # addi t1, zero, 0x55
.4byte 0x5e034657  # vmv.v.x v12, t1
.4byte 0x07700313  # addi t1, zero, 0x77
.4byte 0x5e034757  # vmv.v.x v14, t1
.4byte 0x09900313  # addi t1, zero, 0x99
.4byte 0x42036457  # vmv.s.x v8, t1
# 1. A store, then at once a load of the same bytes into another register.
.4byte 0x04040e13  # addi t3, s0, 64
.4byte 0x02046427  # vse32.v v8, (s0)
.assert trap == 0 "store before the load of its bytes retires"
.4byte 0x02046487  # vle32.v v9, (s0)
.assert trap == 0 "load of the stored bytes retires"
.4byte 0x00046503  # lwu a0, 0(s0)
.assert rd_addr == 10 "stored word 0 writes x10"
.assert rd_wdata == 0x99 "stored word 0"
.4byte 0x00446503  # lwu a0, 4(s0)
.assert rd_addr == 10 "stored word 1 writes x10"
.assert rd_wdata == 0x11 "stored word 1"
.4byte 0x00846503  # lwu a0, 8(s0)
.assert rd_addr == 10 "stored word 2 writes x10"
.assert rd_wdata == 0x11 "stored word 2"
.4byte 0x00c46503  # lwu a0, 12(s0)
.assert rd_addr == 10 "stored word 3 writes x10"
.assert rd_wdata == 0x11 "stored word 3"
.4byte 0x020e64a7  # vse32.v v9, (t3)
.assert trap == 0 "copy of the loaded register retires"
.4byte 0x000e6503  # lwu a0, 0(t3)
.assert rd_addr == 10 "loaded word 0 writes x10"
.assert rd_wdata == 0x99 "loaded word 0"
.4byte 0x004e6503  # lwu a0, 4(t3)
.assert rd_addr == 10 "loaded word 1 writes x10"
.assert rd_wdata == 0x11 "loaded word 1"
.4byte 0x008e6503  # lwu a0, 8(t3)
.assert rd_addr == 10 "loaded word 2 writes x10"
.assert rd_wdata == 0x11 "loaded word 2"
.4byte 0x00ce6503  # lwu a0, 12(t3)
.assert rd_addr == 10 "loaded word 3 writes x10"
.assert rd_wdata == 0x11 "loaded word 3"
# 2. A load, then at once a store over the same bytes from another register.
.4byte 0x08040393  # addi t2, s0, 128
.4byte 0x0c040e93  # addi t4, s0, 192
.4byte 0x03100313  # addi t1, zero, 0x31
.4byte 0x0063a023  # sw t1, 0(t2)
.4byte 0x03200313  # addi t1, zero, 0x32
.4byte 0x0063a223  # sw t1, 4(t2)
.4byte 0x03300313  # addi t1, zero, 0x33
.4byte 0x0063a423  # sw t1, 8(t2)
.4byte 0x03400313  # addi t1, zero, 0x34
.4byte 0x0063a623  # sw t1, 12(t2)
.4byte 0x0203e687  # vle32.v v13, (t2)
.assert trap == 0 "load before the store over its bytes retires"
.4byte 0x0203e5a7  # vse32.v v11, (t2)
.assert trap == 0 "store over the loaded bytes retires"
.4byte 0x0003e503  # lwu a0, 0(t2)
.assert rd_addr == 10 "overwritten word 0 writes x10"
.assert rd_wdata == 0x44 "overwritten word 0"
.4byte 0x0043e503  # lwu a0, 4(t2)
.assert rd_addr == 10 "overwritten word 1 writes x10"
.assert rd_wdata == 0x44 "overwritten word 1"
.4byte 0x0083e503  # lwu a0, 8(t2)
.assert rd_addr == 10 "overwritten word 2 writes x10"
.assert rd_wdata == 0x44 "overwritten word 2"
.4byte 0x00c3e503  # lwu a0, 12(t2)
.assert rd_addr == 10 "overwritten word 3 writes x10"
.assert rd_wdata == 0x44 "overwritten word 3"
.4byte 0x020ee6a7  # vse32.v v13, (t4)
.assert trap == 0 "copy of the register loaded first retires"
.4byte 0x000ee503  # lwu a0, 0(t4)
.assert rd_addr == 10 "older word 0 writes x10"
.assert rd_wdata == 0x31 "older word 0"
.4byte 0x004ee503  # lwu a0, 4(t4)
.assert rd_addr == 10 "older word 1 writes x10"
.assert rd_wdata == 0x32 "older word 1"
.4byte 0x008ee503  # lwu a0, 8(t4)
.assert rd_addr == 10 "older word 2 writes x10"
.assert rd_wdata == 0x33 "older word 2"
.4byte 0x00cee503  # lwu a0, 12(t4)
.assert rd_addr == 10 "older word 3 writes x10"
.assert rd_wdata == 0x34 "older word 3"
# 3. Two stores into one sector; the second covers the first's upper half.
.4byte 0x10040f13  # addi t5, s0, 256
.4byte 0x10840f93  # addi t6, s0, 264
.4byte 0x020f65a7  # vse32.v v11, (t5)
.assert trap == 0 "first store into the sector retires"
.4byte 0x020fe627  # vse32.v v12, (t6)
.assert trap == 0 "second store into the sector retires"
.4byte 0x000f6503  # lwu a0, 0(t5)
.assert rd_addr == 10 "sector word 0 writes x10"
.assert rd_wdata == 0x44 "sector word 0"
.4byte 0x004f6503  # lwu a0, 4(t5)
.assert rd_addr == 10 "sector word 1 writes x10"
.assert rd_wdata == 0x44 "sector word 1"
.4byte 0x008f6503  # lwu a0, 8(t5)
.assert rd_addr == 10 "sector word 2 writes x10"
.assert rd_wdata == 0x55 "sector word 2"
.4byte 0x00cf6503  # lwu a0, 12(t5)
.assert rd_addr == 10 "sector word 3 writes x10"
.assert rd_wdata == 0x55 "sector word 3"
.4byte 0x010f6503  # lwu a0, 16(t5)
.assert rd_addr == 10 "sector word 4 writes x10"
.assert rd_wdata == 0x55 "sector word 4"
.4byte 0x014f6503  # lwu a0, 20(t5)
.assert rd_addr == 10 "sector word 5 writes x10"
.assert rd_wdata == 0x55 "sector word 5"
# 4. A cached store, then at once an uncached vector load and store.
.4byte 0x14040693  # addi a3, s0, 320
.4byte 0x18040713  # addi a4, s0, 384
.4byte 0x06100313  # addi t1, zero, 0x61
.4byte 0x0064a023  # sw t1, 0(s1)
.4byte 0x06200313  # addi t1, zero, 0x62
.4byte 0x0064a223  # sw t1, 4(s1)
.4byte 0x06300313  # addi t1, zero, 0x63
.4byte 0x0064a423  # sw t1, 8(s1)
.4byte 0x06400313  # addi t1, zero, 0x64
.4byte 0x0064a623  # sw t1, 12(s1)
.4byte 0x0206e727  # vse32.v v14, (a3)
.assert trap == 0 "cached store before uncached accesses retires"
.4byte 0x0204e787  # vle32.v v15, (s1)
.assert trap == 0 "uncached vector load retires"
.4byte 0x0204e727  # vse32.v v14, (s1)
.assert trap == 0 "uncached vector store retires"
.4byte 0x0006e503  # lwu a0, 0(a3)
.assert rd_addr == 10 "cached word 0 writes x10"
.assert rd_wdata == 0x77 "cached word 0"
.4byte 0x0046e503  # lwu a0, 4(a3)
.assert rd_addr == 10 "cached word 1 writes x10"
.assert rd_wdata == 0x77 "cached word 1"
.4byte 0x0086e503  # lwu a0, 8(a3)
.assert rd_addr == 10 "cached word 2 writes x10"
.assert rd_wdata == 0x77 "cached word 2"
.4byte 0x00c6e503  # lwu a0, 12(a3)
.assert rd_addr == 10 "cached word 3 writes x10"
.assert rd_wdata == 0x77 "cached word 3"
.4byte 0x020767a7  # vse32.v v15, (a4)
.assert trap == 0 "copy of the uncached load retires"
.4byte 0x00076503  # lwu a0, 0(a4)
.assert rd_addr == 10 "uncached loaded word 0 writes x10"
.assert rd_wdata == 0x61 "uncached loaded word 0"
.4byte 0x00476503  # lwu a0, 4(a4)
.assert rd_addr == 10 "uncached loaded word 1 writes x10"
.assert rd_wdata == 0x62 "uncached loaded word 1"
.4byte 0x00876503  # lwu a0, 8(a4)
.assert rd_addr == 10 "uncached loaded word 2 writes x10"
.assert rd_wdata == 0x63 "uncached loaded word 2"
.4byte 0x00c76503  # lwu a0, 12(a4)
.assert rd_addr == 10 "uncached loaded word 3 writes x10"
.assert rd_wdata == 0x64 "uncached loaded word 3"
.4byte 0x0004e503  # lwu a0, 0(s1)
.assert rd_addr == 10 "uncached stored word 0 writes x10"
.assert rd_wdata == 0x77 "uncached stored word 0"
.4byte 0x0044e503  # lwu a0, 4(s1)
.assert rd_addr == 10 "uncached stored word 1 writes x10"
.assert rd_wdata == 0x77 "uncached stored word 1"
.4byte 0x0084e503  # lwu a0, 8(s1)
.assert rd_addr == 10 "uncached stored word 2 writes x10"
.assert rd_wdata == 0x77 "uncached stored word 2"
.4byte 0x00c4e503  # lwu a0, 12(s1)
.assert rd_addr == 10 "uncached stored word 3 writes x10"
.assert rd_wdata == 0x77 "uncached stored word 3"
# 5. A cached store, a fence, and its readback.
.4byte 0x1c040793  # addi a5, s0, 448
.4byte 0x0207e627  # vse32.v v12, (a5)
.assert trap == 0 "cached store before a fence retires"
.4byte 0x0ff0000f  # fence
.4byte 0x0007e503  # lwu a0, 0(a5)
.assert rd_addr == 10 "fenced word 0 writes x10"
.assert rd_wdata == 0x55 "fenced word 0"
.4byte 0x0047e503  # lwu a0, 4(a5)
.assert rd_addr == 10 "fenced word 1 writes x10"
.assert rd_wdata == 0x55 "fenced word 1"
.4byte 0x0087e503  # lwu a0, 8(a5)
.assert rd_addr == 10 "fenced word 2 writes x10"
.assert rd_wdata == 0x55 "fenced word 2"
.4byte 0x00c7e503  # lwu a0, 12(a5)
.assert rd_addr == 10 "fenced word 3 writes x10"
.assert rd_wdata == 0x55 "fenced word 3"
# 6. A cached store, then at once an AMO and an LR/SC pair on its bytes.
.4byte 0x20040e13  # addi t3, s0, 512
.4byte 0x20440e93  # addi t4, s0, 516
.4byte 0x01000313  # addi t1, zero, 0x10
.4byte 0x020e6727  # vse32.v v14, (t3)
.assert trap == 0 "cached store before atomics retires"
.4byte 0x006e252f  # amoadd.w a0, t1, (t3)
.assert trap == 0 "AMO after the store retires"
.assert rd_addr == 10 "AMO reads the stored word writes x10"
.assert rd_wdata == 0x77 "AMO reads the stored word"
.4byte 0x100ea52f  # lr.w a0, (t4)
.assert trap == 0 "LR after the AMO retires"
.assert rd_addr == 10 "LR reads the stored word writes x10"
.assert rd_wdata == 0x77 "LR reads the stored word"
.4byte 0x186ea5af  # sc.w a1, t1, (t4)
.assert trap == 0 "SC after the LR retires"
.assert rd_addr == 11 "SC succeeds writes x11"
.assert rd_wdata == 0x0 "SC succeeds"
.4byte 0x000e6503  # lwu a0, 0(t3)
.assert rd_addr == 10 "atomic word 0 writes x10"
.assert rd_wdata == 0x87 "atomic word 0"
.4byte 0x004e6503  # lwu a0, 4(t3)
.assert rd_addr == 10 "atomic word 1 writes x10"
.assert rd_wdata == 0x10 "atomic word 1"
.4byte 0x008e6503  # lwu a0, 8(t3)
.assert rd_addr == 10 "atomic word 2 writes x10"
.assert rd_wdata == 0x77 "atomic word 2"
.4byte 0x00ce6503  # lwu a0, 12(t3)
.assert rd_addr == 10 "atomic word 3 writes x10"
.assert rd_wdata == 0x77 "atomic word 3"
.4byte 0x42902557  # vmv.x.s a0, v9
.assert rd_addr == 10 "loaded element zero writes x10"
.assert rd_wdata == 0x99 "loaded element zero"
