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

/* Place the two code pages at fixed physical addresses in low instruction
 * BRAM. The program itself, and its copies of these pages, are in DDR. */
SECTIONS
{
    .bram_tail 0x00010c00 : AT(0x00010c00) {
        KEEP(*(.bram_tail))
    }
    .bram_head 0x00014000 : AT(0x00014000) {
        KEEP(*(.bram_head))
    }
}
INSERT AFTER .boot;

ASSERT(SIZEOF(.bram_tail) == 0x400, "The first page's code must end at the page boundary")
ASSERT(__bss_end <= 0x80020000, "DDR program sections overlap fixed page targets")
