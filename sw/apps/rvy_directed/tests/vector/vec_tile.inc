//    Copyright (c) 2026 John Goodacre.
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

// Shared code of the tile programs: the tile loads and stores of Zvvm, which
// the assembler does not know, and what a tile of 32-bit elements at LMUL 4
// leaves in registers and memory. At VLEN 256 such a tile has up to eight
// lines of four elements, and element e of line l is element l of register e
// of the group.
//
// VMTL and VMTS are the tile load and store, VMTTL the transposing load, and
// VMTL_M the load masked by v0. The register group is given by its number;
// rs2 holds the leading dimension in elements, the distance from one line to
// the next (zero: no gap).
.macro VMTL vd, rs1, rs2
    .insn r 0x07, 7, 0x09, x\vd, \rs1, \rs2
.endm
.macro VMTL_M vd, rs1, rs2
    .insn r 0x07, 7, 0x08, x\vd, \rs1, \rs2
.endm
.macro VMTTL vd, rs1, rs2
    .insn r 0x07, 7, 0x0b, x\vd, \rs1, \rs2
.endm
.macro VMTS vs3, rs1, rs2
    .insn r 0x27, 7, 0x09, x\vs3, \rs1, \rs2
.endm

// ELEM_EXP line, elem, src, from: the expected group holds the four bytes at
// byte `from` of the area at src in this element of this line. LINE_EXP: the
// 16 bytes there are the line.
.macro ELEM_EXP line, elem, src, from
    EXP_COPY 32 * \elem + 4 * \line, \src, \from, 4
.endm
.macro LINE_EXP line, src, from
    .irp    e, 0, 1, 2, 3
    ELEM_EXP \line, \e, \src, 4 * \e + \from
    .endr
.endm
// ELEM_MEM to, line, elem: the expected memory holds, at byte `to`, this
// element of a group loaded from byte 0x20 of the pattern at s1. LINE_MEM:
// the line's 16 bytes.
.macro ELEM_MEM to, line, elem
    EXP_COPY \to, s1, 0x20 + 32 * \elem + 4 * \line, 4
.endm
.macro LINE_MEM to, line
    .irp    e, 0, 1, 2, 3
    ELEM_MEM 4 * \e + \to, \line, \e
    .endr
.endm

// PLANT base, cap: a capability in each of the granules at 0, 16, 32 and 48.
.macro PLANT base, cap
    .irp    i, 0, 1, 2, 3
    sy      \cap, 16 * \i(\base)
    .endr
.endm
// CHECK_TAGS name, base, mask: bit i of the mask is the tag of granule i.
.macro CHECK_TAGS name, base, mask
    li      a5, 0
    .irp    i, 3, 2, 1, 0
    ly      a3, 16 * \i(\base)
    ytagr   a4, a3
    slli    a5, a5, 1
    or      a5, a5, a4
    .endr
    CHECK_EQ "\name", a5, \mask
.endm
