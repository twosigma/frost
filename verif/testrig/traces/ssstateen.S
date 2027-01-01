# Smstateen/Ssstateen v1.0 without H: shared Sail fields and access gates.
# The shared mask includes mstateen0.TIDC and sstateen0.TIDC (bit 3).
# AIA fields are covered in ssstateen_test because Sail has no AIA.
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30c, op 2, x0, rd x5: rd_wdata"
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30d, op 2, x0, rd x5: rd_wdata"
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30e, op 2, x0, rd x5: rd_wdata"
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30f, op 2, x0, rd x5: rd_wdata"
.4byte 0x10c022f3 # CSR 0x10c, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10c, op 2, x0, rd x5: rd_wdata"
.4byte 0x10d022f3 # CSR 0x10d, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10d, op 2, x0, rd x5: rd_wdata"
.4byte 0x10e022f3 # CSR 0x10e, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10e, op 2, x0, rd x5: rd_wdata"
.4byte 0x10f022f3 # CSR 0x10f, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10f, op 2, x0, rd x5: rd_wdata"
.4byte 0xe40000b7 # lui x1, 0xe4000
.4byte 0xfff0809b # addiw x1, x1, -1
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0xfff00393 # addi x7, x0, -1
.4byte 0x02039393 # slli x7, x7, 32
.4byte 0x0203d393 # srli x7, x7, 32
.4byte 0x0070e0b3 # or x1, x1, x7
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert rd_wdata == 0xc000000000000008 "CSR 0x30c, op 2, x0, rd x5: rd_wdata"
.4byte 0x30c0b2f3 # CSR 0x30c, op 3, x1, rd x5
.assert rd_wdata == 0xc000000000000008 "CSR 0x30c, op 3, x1, rd x5: rd_wdata"
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30c, op 2, x0, rd x5: rd_wdata"
.4byte 0x30c0a2f3 # CSR 0x30c, op 2, x1, rd x5
.assert rd_wdata == 0x0 "CSR 0x30c, op 2, x1, rd x5: rd_wdata"
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert rd_wdata == 0xc000000000000008 "CSR 0x30c, op 2, x0, rd x5: rd_wdata"
.4byte 0x30cfd2f3 # CSR 0x30c, op 5, x31, rd x5
.assert rd_wdata == 0xc000000000000008 "CSR 0x30c, op 5, x31, rd x5: rd_wdata"
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert rd_wdata == 0x8 "CSR 0x30c, op 2, x0, rd x5: rd_wdata"
.4byte 0xfff00093 # addi x1, x0, -1
.4byte 0x30d09073 # CSR 0x30d, op 1, x1, rd x0
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30d, op 2, x0, rd x5: rd_wdata"
.4byte 0x30d0b2f3 # CSR 0x30d, op 3, x1, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30d, op 3, x1, rd x5: rd_wdata"
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30d, op 2, x0, rd x5: rd_wdata"
.4byte 0x30d0a2f3 # CSR 0x30d, op 2, x1, rd x5
.assert rd_wdata == 0x0 "CSR 0x30d, op 2, x1, rd x5: rd_wdata"
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30d, op 2, x0, rd x5: rd_wdata"
.4byte 0x30dfd2f3 # CSR 0x30d, op 5, x31, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30d, op 5, x31, rd x5: rd_wdata"
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30d, op 2, x0, rd x5: rd_wdata"
.4byte 0xfff00093 # addi x1, x0, -1
.4byte 0x30e09073 # CSR 0x30e, op 1, x1, rd x0
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30e, op 2, x0, rd x5: rd_wdata"
.4byte 0x30e0b2f3 # CSR 0x30e, op 3, x1, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30e, op 3, x1, rd x5: rd_wdata"
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30e, op 2, x0, rd x5: rd_wdata"
.4byte 0x30e0a2f3 # CSR 0x30e, op 2, x1, rd x5
.assert rd_wdata == 0x0 "CSR 0x30e, op 2, x1, rd x5: rd_wdata"
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30e, op 2, x0, rd x5: rd_wdata"
.4byte 0x30efd2f3 # CSR 0x30e, op 5, x31, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30e, op 5, x31, rd x5: rd_wdata"
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30e, op 2, x0, rd x5: rd_wdata"
.4byte 0xfff00093 # addi x1, x0, -1
.4byte 0x30f09073 # CSR 0x30f, op 1, x1, rd x0
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30f, op 2, x0, rd x5: rd_wdata"
.4byte 0x30f0b2f3 # CSR 0x30f, op 3, x1, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30f, op 3, x1, rd x5: rd_wdata"
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30f, op 2, x0, rd x5: rd_wdata"
.4byte 0x30f0a2f3 # CSR 0x30f, op 2, x1, rd x5
.assert rd_wdata == 0x0 "CSR 0x30f, op 2, x1, rd x5: rd_wdata"
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30f, op 2, x0, rd x5: rd_wdata"
.4byte 0x30ffd2f3 # CSR 0x30f, op 5, x31, rd x5
.assert rd_wdata == 0x8000000000000000 "CSR 0x30f, op 5, x31, rd x5: rd_wdata"
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x30f, op 2, x0, rd x5: rd_wdata"
.4byte 0xfff00093 # addi x1, x0, -1
.4byte 0x10c09073 # CSR 0x10c, op 1, x1, rd x0
.4byte 0x10c022f3 # CSR 0x10c, op 2, x0, rd x5
.assert rd_wdata == 0x8 "CSR 0x10c, op 2, x0, rd x5: rd_wdata"
.4byte 0xfff00093 # addi x1, x0, -1
.4byte 0x10d09073 # CSR 0x10d, op 1, x1, rd x0
.4byte 0x10d022f3 # CSR 0x10d, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10d, op 2, x0, rd x5: rd_wdata"
.4byte 0xfff00093 # addi x1, x0, -1
.4byte 0x10e09073 # CSR 0x10e, op 1, x1, rd x0
.4byte 0x10e022f3 # CSR 0x10e, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10e, op 2, x0, rd x5: rd_wdata"
.4byte 0xfff00093 # addi x1, x0, -1
.4byte 0x10f09073 # CSR 0x10f, op 1, x1, rd x0
.4byte 0x10f022f3 # CSR 0x10f, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10f, op 2, x0, rd x5: rd_wdata"
.4byte 0x800020b7 # lui x1, 0x80002
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x30509073 # CSR 0x305, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30209073 # CSR 0x302, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c022f3 # CSR 0x10c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c092f3 # CSR 0x10c, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10c, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10cfe2f3 # CSR 0x10c, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10c, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30d09073 # CSR 0x30d, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d022f3 # CSR 0x10d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d092f3 # CSR 0x10d, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10d, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10dfe2f3 # CSR 0x10d, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10d, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30e09073 # CSR 0x30e, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e022f3 # CSR 0x10e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e092f3 # CSR 0x10e, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10e, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10efe2f3 # CSR 0x10e, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10e, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30f09073 # CSR 0x30f, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f022f3 # CSR 0x10f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f092f3 # CSR 0x10f, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10f, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10ffe2f3 # CSR 0x10f, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10f, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60c022f3 # CSR 0x60c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60d022f3 # CSR 0x60d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60e022f3 # CSR 0x60e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60f022f3 # CSR 0x60f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31c022f3 # CSR 0x31c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31d022f3 # CSR 0x31d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31e022f3 # CSR 0x31e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31f022f3 # CSR 0x31f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61c022f3 # CSR 0x61c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61d022f3 # CSR 0x61d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61e022f3 # CSR 0x61e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61f022f3 # CSR 0x61f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c022f3 # CSR 0x10c, op 2, x0, rd x5
.assert trap == 0x0 "CSR 0x10c, op 2, x0, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c092f3 # CSR 0x10c, op 1, x1, rd x5
.assert trap == 0x0 "CSR 0x10c, op 1, x1, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10cfe2f3 # CSR 0x10c, op 6, x31, rd x5
.assert trap == 0x0 "CSR 0x10c, op 6, x31, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30d09073 # CSR 0x30d, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d022f3 # CSR 0x10d, op 2, x0, rd x5
.assert trap == 0x0 "CSR 0x10d, op 2, x0, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d092f3 # CSR 0x10d, op 1, x1, rd x5
.assert trap == 0x0 "CSR 0x10d, op 1, x1, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10dfe2f3 # CSR 0x10d, op 6, x31, rd x5
.assert trap == 0x0 "CSR 0x10d, op 6, x31, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30e09073 # CSR 0x30e, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e022f3 # CSR 0x10e, op 2, x0, rd x5
.assert trap == 0x0 "CSR 0x10e, op 2, x0, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e092f3 # CSR 0x10e, op 1, x1, rd x5
.assert trap == 0x0 "CSR 0x10e, op 1, x1, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10efe2f3 # CSR 0x10e, op 6, x31, rd x5
.assert trap == 0x0 "CSR 0x10e, op 6, x31, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30f09073 # CSR 0x30f, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f022f3 # CSR 0x10f, op 2, x0, rd x5
.assert trap == 0x0 "CSR 0x10f, op 2, x0, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f092f3 # CSR 0x10f, op 1, x1, rd x5
.assert trap == 0x0 "CSR 0x10f, op 1, x1, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10ffe2f3 # CSR 0x10f, op 6, x31, rd x5
.assert trap == 0x0 "CSR 0x10f, op 6, x31, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60c022f3 # CSR 0x60c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60d022f3 # CSR 0x60d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60e022f3 # CSR 0x60e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60f022f3 # CSR 0x60f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31c022f3 # CSR 0x31c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31d022f3 # CSR 0x31d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31e022f3 # CSR 0x31e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31f022f3 # CSR 0x31f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61c022f3 # CSR 0x61c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61d022f3 # CSR 0x61d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61e022f3 # CSR 0x61e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61f022f3 # CSR 0x61f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c022f3 # CSR 0x10c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c092f3 # CSR 0x10c, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10c, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10cfe2f3 # CSR 0x10c, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10c, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30d09073 # CSR 0x30d, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d022f3 # CSR 0x10d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d092f3 # CSR 0x10d, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10d, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10dfe2f3 # CSR 0x10d, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10d, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30e09073 # CSR 0x30e, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e022f3 # CSR 0x10e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e092f3 # CSR 0x10e, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10e, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10efe2f3 # CSR 0x10e, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10e, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30f09073 # CSR 0x30f, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f022f3 # CSR 0x10f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f092f3 # CSR 0x10f, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10f, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10ffe2f3 # CSR 0x10f, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10f, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60c022f3 # CSR 0x60c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60d022f3 # CSR 0x60d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60e022f3 # CSR 0x60e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60f022f3 # CSR 0x60f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31c022f3 # CSR 0x31c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31d022f3 # CSR 0x31d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31e022f3 # CSR 0x31e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31f022f3 # CSR 0x31f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61c022f3 # CSR 0x61c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61d022f3 # CSR 0x61d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61e022f3 # CSR 0x61e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61f022f3 # CSR 0x61f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c022f3 # CSR 0x10c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10c092f3 # CSR 0x10c, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10c, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10cfe2f3 # CSR 0x10c, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10c, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30d09073 # CSR 0x30d, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d022f3 # CSR 0x10d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10d092f3 # CSR 0x10d, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10d, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10dfe2f3 # CSR 0x10d, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10d, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30e09073 # CSR 0x30e, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e022f3 # CSR 0x10e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10e092f3 # CSR 0x10e, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10e, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10efe2f3 # CSR 0x10e, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10e, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30f09073 # CSR 0x30f, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f022f3 # CSR 0x10f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x10f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10f092f3 # CSR 0x10f, op 1, x1, rd x5
.assert trap == 0x1 "CSR 0x10f, op 1, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10ffe2f3 # CSR 0x10f, op 6, x31, rd x5
.assert trap == 0x1 "CSR 0x10f, op 6, x31, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30c022f3 # CSR 0x30c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30d022f3 # CSR 0x30d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30e022f3 # CSR 0x30e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x30f022f3 # CSR 0x30f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x30f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60c022f3 # CSR 0x60c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60d022f3 # CSR 0x60d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60e022f3 # CSR 0x60e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x60f022f3 # CSR 0x60f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x60f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31c022f3 # CSR 0x31c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31d022f3 # CSR 0x31d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31e022f3 # CSR 0x31e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x31f022f3 # CSR 0x31f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x31f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61c022f3 # CSR 0x61c, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61c, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61d022f3 # CSR 0x61d, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61d, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61e022f3 # CSR 0x61e, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61e, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x61f022f3 # CSR 0x61f, op 2, x0, rd x5
.assert trap == 0x1 "CSR 0x61f, op 2, x0, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x0 "andi x5, x5, 3: rd_wdata"
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x10a09073 # CSR 0x10a, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10a0e2f3 # CSR 0x10a, op 6, x1, rd x5
.assert trap == 0x1 "CSR 0x10a, op 6, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x10a022f3 # CSR 0x10a, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10a, op 2, x0, rd x5: rd_wdata"
.4byte 0x400000b7 # lui x1, 0x40000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x10a09073 # CSR 0x10a, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10a0e2f3 # CSR 0x10a, op 6, x1, rd x5
.assert trap == 0x0 "CSR 0x10a, op 6, x1, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x10a022f3 # CSR 0x10a, op 2, x0, rd x5
.assert rd_wdata == 0x1 "CSR 0x10a, op 2, x0, rd x5: rd_wdata"
.4byte 0x800000b7 # lui x1, 0x80000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x10a09073 # CSR 0x10a, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10a0e2f3 # CSR 0x10a, op 6, x1, rd x5
.assert trap == 0x1 "CSR 0x10a, op 6, x1, rd x5: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x2 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x10a022f3 # CSR 0x10a, op 2, x0, rd x5
.assert rd_wdata == 0x0 "CSR 0x10a, op 2, x0, rd x5: rd_wdata"
.4byte 0xc00000b7 # lui x1, 0xc0000
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30c09073 # CSR 0x30c, op 1, x1, rd x0
.4byte 0x00000093 # addi x1, x0, 0
.4byte 0x10a09073 # CSR 0x10a, op 1, x1, rd x0
.4byte 0x000010b7 # lui x1, 0x1
.4byte 0x8000809b # addiw x1, x1, -2048
.4byte 0x30009073 # CSR 0x300, op 1, x1, rd x0
.4byte 0x800010b7 # lui x1, 0x80001
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x34109073 # CSR 0x341, op 1, x1, rd x0
.4byte 0x30200073 # mret
.4byte 0x10a0e2f3 # CSR 0x10a, op 6, x1, rd x5
.assert trap == 0x0 "CSR 0x10a, op 6, x1, rd x5: trap"
.4byte 0x00000073 # ecall
.assert trap == 0x1 "ecall: trap"
.4byte 0x342022f3 # CSR 0x342, op 2, x0, rd x5
.assert rd_wdata == 0x9 "CSR 0x342, op 2, x0, rd x5: rd_wdata"
.4byte 0x300022f3 # CSR 0x300, op 2, x0, rd x5
.4byte 0x00b2d293 # srli x5, x5, 11
.4byte 0x0032f293 # andi x5, x5, 3
.assert rd_wdata == 0x1 "andi x5, x5, 3: rd_wdata"
.4byte 0x10a022f3 # CSR 0x10a, op 2, x0, rd x5
.assert rd_wdata == 0x1 "CSR 0x10a, op 2, x0, rd x5: rd_wdata"
