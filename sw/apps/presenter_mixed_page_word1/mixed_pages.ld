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

/* Place the low-BRAM split halfword, alias word, loops and control pages at
 * fixed physical addresses in low instruction BRAM while leaving the program
 * runtime in DDR above the boot stub. */
SECTIONS
{
    .bram_alias 0x00004000 : AT(0x00004000) {
        KEEP(*(.bram_alias))
    }
    .bram_span 0x0000cff4 : AT(0x0000cff4) {
        KEEP(*(.bram_span))
    }
    .bram_compact 0x0000eff4 : AT(0x0000eff4) {
        KEEP(*(.bram_compact))
    }
    .bram_split 0x00010ffc : AT(0x00010ffc) {
        KEEP(*(.bram_split))
    }
    .bram_ctrl0 0x00012ffc : AT(0x00012ffc) {
        KEEP(*(.bram_ctrl0))
    }
    .bram_ctrl1 0x00014000 : AT(0x00014000) {
        KEEP(*(.bram_ctrl1))
    }
    .bram_exit 0x00016000 : AT(0x00016000) {
        KEEP(*(.bram_exit))
    }
}
INSERT AFTER .boot;

ASSERT(SIZEOF(.bram_span) == 12 && SIZEOF(.bram_compact) == 12, "Loop must end at the page boundary")
ASSERT(__bss_end <= 0x80020000, "DDR program sections overlap fixed page targets")
