# RV64Y in Integer Pointer Mode. Check the reset state, M/S/U enable gates,
# and the trap cause, faulting instruction and return PC after MRET.
.noshrink
.4byte 0x301022f3 # csrr x5, misa
.4byte 0x0182d293 # srli x5, x5, 24
.4byte 0x0012f293 # andi x5, x5, 1
.assert rd_wdata == 1 "misa.Y"
.4byte 0x30a022f3 # csrr x5, menvcfg
.4byte 0x2002f293 # andi x5, x5, 512
.assert rd_wdata == 0 "menvcfg.Y resets clear"
.4byte 0x10a022f3 # csrr x5, senvcfg
.4byte 0x2002f293 # andi x5, x5, 512
.assert rd_wdata == 0 "senvcfg.Y resets clear"
.4byte 0x01f00093 # li x1, 31
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x30209073 # csrw medeleg, x1
.4byte 0x302022f3 # csrr x5, medeleg
.assert rd_wdata == 0x1f00000000 "delegatable capability exceptions"
.4byte 0x30201073 # csrw medeleg, x0
.4byte 0x03f02173 # csrr y2, ddc
.assert trap == 0 "M-mode can read ddc"
.4byte 0xf44102fb # ytagr x5, y2
.assert rd_wdata == 1 "reset ddc is tagged"

# Trap to 0x80002000. Return to 0x80001000 in S-mode.
.4byte 0x800020b7 # lui x1, 0x80002
.4byte 0x02009093 # slli x1, x1, 32
.4byte 0x0200d093 # srli x1, x1, 32
.4byte 0x30509073 # csrw mtvec, x1
.4byte 0x800011b7 # lui x3, 0x80001
.4byte 0x02019193 # slli x3, x3, 32
.4byte 0x0201d193 # srli x3, x3, 32
.4byte 0x34119073 # csrw mepc, x3
.4byte 0x00001237 # lui x4, 1
.4byte 0x8002021b # addiw x4, x4, -2048
.4byte 0x30021073 # csrw mstatus, x4
.4byte 0x30200073 # mret
.4byte 0xf44102fb # ytagr x5, y2
.assert trap == 1 "menvcfg.Y gates S-mode"
.4byte 0x342022f3 # csrr x5, mcause
.assert rd_wdata == 2 "illegal instruction"
.4byte 0x343022f3 # csrr x5, mtval
.assert rd_wdata == 0xf44102fb "faulting YTAGR"
.4byte 0x341022f3 # csrr x5, mepc
.assert rd_wdata == 0x80001000 "faulting PC"

# Enable S-mode and retry the same instruction.
.4byte 0x20000093 # li x1, 512
.4byte 0x30a0a073 # csrs menvcfg, x1
.4byte 0x30200073 # mret
.4byte 0xf44102fb # ytagr x5, y2
.assert trap == 0 "S-mode retry"
.assert rd_wdata == 1 "y2 survived the trap"
.4byte 0x00000073 # ecall
.assert trap == 1 "return to M-mode"
.4byte 0x342022f3 # csrr x5, mcause
.assert rd_wdata == 9 "supervisor ecall"

# Enable U-mode only after observing its disabled-CSR trap.
.4byte 0x34119073 # csrw mepc, x3
.4byte 0x30001073 # csrw mstatus, x0
.4byte 0x30200073 # mret
.4byte 0x03f02173 # csrr y2, ddc
.assert trap == 1 "senvcfg.Y gates U-mode"
.4byte 0x342022f3 # csrr x5, mcause
.assert rd_wdata == 2 "illegal CSR access"
.4byte 0x343022f3 # csrr x5, mtval
.assert rd_wdata == 0x03f02173 "faulting DDC read"
.4byte 0x10a0a073 # csrs senvcfg, x1
.4byte 0x30200073 # mret
.4byte 0x03f02173 # csrr y2, ddc
.assert trap == 0 "U-mode retry"
.4byte 0xf44102fb # ytagr x5, y2
.assert trap == 0 "U-mode YTAGR"
.assert rd_wdata == 1 "U-mode can read ddc"
