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

    .section .bram_split, "ax", @progbits
    .4byte 0x00930001   /* c.nop at 0x10ffc + low halfword 0x0093 at 0x10ffe */

    .section .bram_ctrl0, "ax", @progbits
    .4byte 0x00930001   /* c.nop at 0x12ffc + low halfword 0x0093 at 0x12ffe */

    .section .bram_ctrl1, "ax", @progbits
    .4byte 0x00010010   /* high halfword 0x0010 at 0x14000 + c.nop at 0x14002 */
    .4byte 0x00000073   /* ecall at 0x14004 */

    .option pop
