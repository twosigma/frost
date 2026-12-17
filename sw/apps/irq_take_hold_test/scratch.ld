/*
 * Copyright 2026 Two Sigma Open Source, LLC
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/* The page containing the debug slice bypasses the BRAM read cache.
 * Reserve two dwords at the start of that page, below the slice at 0x17c00.
 * The test initializes them in the data copy of BRAM on every boot. */
SECTIONS {
    .irq_scratch 0x17000 (NOLOAD) : {
        irq_uncached_words = .;
        . += 16;
    }
}
INSERT AFTER .bss;

/* Also check data's ROM load image, which can overlap a NOLOAD section. */
ASSERT(LOADADDR(.sdata) >= 0x80000000 ||
       LOADADDR(.sdata) + SIZEOF(.sdata) <= ADDR(.irq_scratch),
       "BRAM image overlaps irq_scratch")
ASSERT(SIZEOF(.cache_profile_rodata) == 0 ||
       ADDR(.cache_profile_rodata) >= 0x80000000 ||
       ADDR(.cache_profile_rodata) + SIZEOF(.cache_profile_rodata) <= ADDR(.irq_scratch),
       "BRAM cache profile overlaps irq_scratch")
