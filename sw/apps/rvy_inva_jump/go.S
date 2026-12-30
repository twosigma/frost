//    Copyright 2026 Two Sigma Open Source, LLC
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

// Enter test code through a chosen PCC and return to C at the trap it takes.
#define YADDRW(rd, cs1, rs2) .insn r 0x7b, 0, 0x0b, rd, cs1, rs2
#define YBNDSW(rd, cs1, rs2) .insn r 0x7b, 0, 0x1b, rd, cs1, rs2
#define YMODEW(rd, cs1, rs2) .insn r 0x7b, 0, 0x2b, rd, cs1, rs2
#define YTAGR(rd, cs1) .insn r 0x7b, 0, 0x7a, rd, cs1, x4
#define YTYPER(rd, cs1) .insn r 0x7b, 0, 0x7a, rd, cs1, x5
#define CAPMODE .4byte 0x5600007b
#define INTMODE .4byte 0x5610007b
    .option norvc
    .text
    .balign 4
    .globl go
go:
    la   t0, save_area
    sd   ra, 0(t0)
    sd   sp, 8(t0)
    sd   s0, 16(t0)
    sd   s1, 24(t0)
    sd   s2, 32(t0)
    sd   s3, 40(t0)
    ld   a1, 0(a0)              // PCC base
    ld   a2, 8(a0)              // PCC length, 0 = infinite
    ld   a3, 16(a0)             // entry address
    ld   a4, 24(a0)             // PCC pointer mode, 1 = integer
    ld   a5, 32(a0)             // target base
    ld   a6, 40(a0)             // target length, 0 = infinite
    ld   a7, 48(a0)             // target address
    ld   t3, 56(a0)             // 1 = the target register holds an integer
    ld   t4, 64(a0)             // satp
    ld   t5, 72(a0)             // MPP bits
    csrw satp, t4
    sfence.vma
    li   t0, 0x1800
    csrc mstatus, t0
    csrs mstatus, t5
    CAPMODE
    csrr t1, 0x03f              // ddc whole: the infinite capability
    YADDRW(t2, t1, a1)
    beqz a2, 1f
    YBNDSW(t2, t2, a2)
1:  YADDRW(t2, t2, a3)
    YMODEW(t2, t2, a4)
    csrw mepc, t2
    YADDRW(s2, t1, a5)
    beqz a6, 2f
    YBNDSW(s2, s2, a6)
2:  YADDRW(s2, s2, a7)
    YMODEW(s2, s2, a4)          // the mode of the PCC, so equal bounds mean an equal PCC
    beqz t3, 3f
    mv   s2, a7
3:  li   ra, 0
    mret

    .balign 4
    .globl inva_trap
inva_trap:
    la   t0, result
    csrr t1, mcause
    sd   t1, 0(t0)
    csrr t1, mtval
    sd   t1, 8(t0)
    csrr t1, mepc
    sd   t1, 16(t0)
    sd   ra, 32(t0)
    CAPMODE
    csrr t2, mepc
    YTAGR(t3, t2)
    YTAGR(t4, ra)
    YTYPER(t5, ra)
    INTMODE
    la   t0, result
    sd   t3, 24(t0)
    sd   t4, 40(t0)
    sd   t5, 48(t0)
    csrw satp, zero
    sfence.vma
    la   t0, save_area
    ld   ra, 0(t0)
    ld   sp, 8(t0)
    ld   s0, 16(t0)
    ld   s1, 24(t0)
    ld   s2, 32(t0)
    ld   s3, 40(t0)
    ret
