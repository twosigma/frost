/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

    .option push
    .option norvc

    .section .bram_alias, "ax", @progbits
    .4byte 0x00010020   /* alias halfword 0x0020 at 0x4000 + c.nop at 0x4002 */
    .4byte 0x00000073   /* ecall at 0x4004 */

    /* Both loops return to ...ff4 without leaving the translated page.
     * Copy these same twelve bytes to DDR for the reverse crossings. */
    .section .bram_span, "ax", @progbits
    .global span_loop
    .option rvc
span_loop:
    c.addi ra, 1
    c.addi a1, -1
    c.nop
    .option norvc
    bne a1, zero, span_loop    /* ...ffa, spans the two fetch windows */
    .option rvc
    c.nop

    .section .bram_compact, "ax", @progbits
    .global compact_loop
compact_loop:
    c.addi ra, 1
    c.addi a1, -1
    c.nop
    c.nop
    c.bnez a1, compact_loop    /* ...ffc, entirely within word 0 */
    c.nop

    .section .bram_exit, "ax", @progbits
    ecall

    .section .bram_split, "ax", @progbits
    .4byte 0x00930001   /* c.nop at 0x10ffc + low halfword 0x0093 at 0x10ffe */

    .section .bram_ctrl0, "ax", @progbits
    .4byte 0x00930001   /* c.nop at 0x12ffc + low halfword 0x0093 at 0x12ffe */

    .section .bram_ctrl1, "ax", @progbits
    .4byte 0x00010010   /* high halfword 0x0010 at 0x14000 + c.nop at 0x14002 */
    .4byte 0x00000073   /* ecall at 0x14004 */

    .option pop
