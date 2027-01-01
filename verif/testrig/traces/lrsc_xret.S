# A successful control SC, then MRET and SRET each clear a fresh LR reservation.
.noshrink
.4byte 0x00004517  # auipc a0, 4: aligned cached DDR scratch
.4byte 0x01200593  # addi a1, x0, 18
.4byte 0x00b53023  # sd a1, 0(a0)
.4byte 0x1005362f  # lr.d a2, (a0)
.assert trap == 0 "control lr.d retires"
.assert rd_wdata == 0x12 "control lr.d reads scratch"
.4byte 0x18b536af  # sc.d a3, a1, (a0)
.assert trap == 0 "control sc.d retires"
.assert rd_wdata == 0 "control sc.d uses the reservation"
.4byte 0x1005362f  # lr.d a2, (a0)
.assert trap == 0 "lr.d before mret retires"
.4byte 0x000022b7  # lui t0, 0x2
.4byte 0x80028293  # addi t0, t0, -2048: MPP=M
.4byte 0x3002a073  # csrs mstatus, t0
.4byte 0x00000297  # auipc t0, 0
.4byte 0x01028293  # addi t0, t0, 16: next instruction after mret
.4byte 0x34129073  # csrw mepc, t0
.4byte 0x30200073  # mret
.assert trap == 0 "mret retires"
.4byte 0x18b536af  # sc.d a3, a1, (a0)
.assert trap == 0 "sc.d after mret retires"
.assert rd_wdata == 1 "mret cancels the reservation"

.4byte 0x1005362f  # lr.d a2, (a0)
.assert trap == 0 "lr.d before sret retires"
.4byte 0x10000293  # addi t0, x0, 256: SPP=S
.4byte 0x1002a073  # csrs sstatus, t0
.4byte 0x00000297  # auipc t0, 0
.4byte 0x01028293  # addi t0, t0, 16: next instruction after sret
.4byte 0x14129073  # csrw sepc, t0
.4byte 0x10200073  # sret
.assert trap == 0 "sret retires"
.4byte 0x18b536af  # sc.d a3, a1, (a0)
.assert trap == 0 "sc.d after sret retires"
.assert rd_wdata == 1 "sret cancels the reservation"
