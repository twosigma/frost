# Exercise both word positions of a low-BRAM doubleword with older device stores.
# Device addresses in this trace use the TestRIG shadow RAM.

.4byte 0x00030cb7 # lui s9, 0x30
.4byte 0x40000e37 # lui t3, 0x40000
.4byte 0x100e0e13 # addi t3, t3, 0x100
.4byte 0x008c8d13 # addi s10, s9, 8
.4byte 0x00cc8c13 # addi s8, s9, 12
.4byte 0x03500393 # addi t2, zero, 0x35
.4byte 0x007d2023 # sw t2, 0(s10)
.assert trap == 0 "instruction retires"
.4byte 0x007c2023 # sw t2, 0(s8)
.assert trap == 0 "instruction retires"

# Reserve the low word after device stores and a store to its neighbor.
.4byte 0x5a500393 # addi t2, zero, 1445
.4byte 0x007e1523 # sh t2, 10(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1623 # sh t2, 12(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1723 # sh t2, 14(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1823 # sh t2, 16(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1923 # sh t2, 18(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1a23 # sh t2, 20(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007c2023 # sw t2, 0(s8)
.assert trap == 0 "instruction retires"
.4byte 0x100d22af # lr.w t0, (s10)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x35 "LR reads the reserved word"
.4byte 0x187d232f # sc.w t1, t2, (s10)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x0 "SC succeeds"
.4byte 0x000d2503 # lw a0, 0(s10)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x5a5 "SC stores to the reserved word"
.4byte 0x000c2503 # lw a0, 0(s8)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x5a5 "the older adjacent store persists"

# Reserve the high word after device stores and a store to its neighbor.
.4byte 0x6b600393 # addi t2, zero, 1718
.4byte 0x007e1523 # sh t2, 10(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1623 # sh t2, 12(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1723 # sh t2, 14(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1823 # sh t2, 16(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1923 # sh t2, 18(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007e1a23 # sh t2, 20(t3)
.assert trap == 0 "instruction retires"
.4byte 0x007d2023 # sw t2, 0(s10)
.assert trap == 0 "instruction retires"
.4byte 0x100c22af # lr.w t0, (s8)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x5a5 "LR reads the reserved word"
.4byte 0x187c232f # sc.w t1, t2, (s8)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x0 "SC succeeds"
.4byte 0x000c2503 # lw a0, 0(s8)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "SC stores to the reserved word"
.4byte 0x000d2503 # lw a0, 0(s10)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "the older adjacent store persists"

# The device stores reach memory.
.4byte 0x00ae5503 # lhu a0, 10(t3)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "device halfword"
.4byte 0x00ce5503 # lhu a0, 12(t3)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "device halfword"
.4byte 0x00ee5503 # lhu a0, 14(t3)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "device halfword"
.4byte 0x010e5503 # lhu a0, 16(t3)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "device halfword"
.4byte 0x012e5503 # lhu a0, 18(t3)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "device halfword"
.4byte 0x014e5503 # lhu a0, 20(t3)
.assert trap == 0 "instruction retires"
.assert rd_wdata == 0x6b6 "device halfword"
