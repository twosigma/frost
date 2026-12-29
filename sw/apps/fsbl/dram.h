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

/* Copyright 2026 John Goodacre */

#ifndef FROST_FSBL_DRAM_H
#define FROST_FSBL_DRAM_H

/* DRAM layout */
#define DRAM_BASE_ADDR 0x80000000UL
#define DRAM_SIZE_BYTES 0x80000000UL /* 2 GiB on VCU118 */
#define DRAM_BLOCK_BYTES 64UL
#define DRAM_OPENSBI_ADDR 0x80000000UL
#define DRAM_UBOOT_ADDR 0x80200000UL
#define DRAM_DTB_ADDR 0x82200000UL
#define DRAM_PROBE_XOR 0xA5A55A5AF00DCAFEULL

#define DRAM_OPENSBI_CLEAR_BYTES 0x00040000u
#define DRAM_UBOOT_CLEAR_BYTES 0x00200000u
#define DRAM_DTB_CLEAR_BYTES 0x00020000u

#endif
