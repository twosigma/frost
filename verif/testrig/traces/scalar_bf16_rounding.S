# A single-precision value halfway between two BF16 values.
.noshrink
.4byte 0x000062b7 # lui t0, 6
.4byte 0x3002a073 # csrs mstatus, t0
.4byte 0x3f8082b7 # lui t0, 0x3f808
.4byte 0xf00280d3 # fmv.w.x f1, t0
.4byte 0x00105073 # csrwi fflags, 0
.4byte 0x44808153 # fcvt.bf16.s f2, f1, rne
.assert trap == 0 "nearest-even conversion retires"
.4byte 0xe2010553 # fmv.x.d a0, f2
.assert rd_wdata == 0xffffffffffff3f80 "nearest-even rounds to the even significand"
.4byte 0x00102573 # csrr a0, fflags
.assert rd_wdata == 1 "rounding sets NX"
.4byte 0x00225073 # csrwi frm, 4
.4byte 0x00105073 # csrwi fflags, 0
.4byte 0x4480f153 # fcvt.bf16.s f2, f1, dyn
.assert trap == 0 "dynamic conversion retires"
.4byte 0xe2010553 # fmv.x.d a0, f2
.assert rd_wdata == 0xffffffffffff3f81 "ties to maximum magnitude round up"
.4byte 0x00102573 # csrr a0, fflags
.assert rd_wdata == 1 "dynamic rounding sets NX"
.4byte 0x406101d3 # fcvt.s.bf16 f3, f2
.assert trap == 0 "widening conversion retires"
.4byte 0xe2018553 # fmv.x.d a0, f3
.assert rd_wdata == 0xffffffff3f810000 "widening preserves the rounded value"
.4byte 0x00102573 # csrr a0, fflags
.assert rd_wdata == 1 "widening preserves accrued NX"
