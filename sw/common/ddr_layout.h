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

#ifndef FROST_DDR_LAYOUT_H
#define FROST_DDR_LAYOUT_H

/*
 * The ends of DDR, for programs that probe them. A program that uses these
 * defines FROST_DDR_CAPACITY_LOG2_BYTES, the size of the installed bank. For a
 * design with the capability tag table the build passes FROST_RVY_TAG_TABLE and
 * FROST_TAG_GRANULE_BYTES (ddr_layout.mk).
 *
 * FROST_DDR_RAW_END is the first address above the bank. FROST_DDR_DATA_END is
 * the first address above the memory a program can use: every access to the tag
 * table, which keeps one bit per granule at the top of DDR, faults. Without the
 * table the two are equal.
 */
#define FROST_DDR_RAW_END (0x80000000ul + (1ul << FROST_DDR_CAPACITY_LOG2_BYTES))
#ifdef FROST_RVY_TAG_TABLE
#define FROST_DDR_DATA_END                                                                         \
    (FROST_DDR_RAW_END - (1ul << FROST_DDR_CAPACITY_LOG2_BYTES) / (8ul * FROST_TAG_GRANULE_BYTES))
#else
#define FROST_DDR_DATA_END FROST_DDR_RAW_END
#endif

#endif /* FROST_DDR_LAYOUT_H */
