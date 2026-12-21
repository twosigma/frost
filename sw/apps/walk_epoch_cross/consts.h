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

/* Plain numeric constants shared by the C driver and the assembly. No C syntax in this file. */
#ifndef WALK_CONSTS_H
#define WALK_CONSTS_H

/* One stable instruction page and one data page, numerically inside ordinary DDR. Bare reaches
 * them directly (view 0). Roots A and B (views 1 and 2) map them onto other physical pages. */
#define VI 0x82000000
#define VD 0x82001000
#define VIEW_CODE(v) (0x82000000 + 0x100000 * (v))
#define VIEW_DATA(v) (0x82001000 + 0x100000 * (v))

/* One logical 64 KiB region at the end of an L0 table and its ordinary neighbor under the next
 * L0 table. */
#define NB 0x401f0000
#define NN 0x40200000
#define NAPOT_A 0x81300000
#define NAPOT_B 0x81310000
#define NEIGHBOR 0x81320000
#define NPTE 0x81002f80 /* the L0 entry for NB: harness leaf table + 8 * 496 */
#define NEIGHBOR_TABLE 0x81007000
#define OFF_DATA 0x7f0 /* data doubleword of a subpage */
#define OFF_VEC 0x7c0  /* four 32-bit elements */

/* The younger-trap trial. */
#define LOAD_VA 0x40008000
#define SENT_VA 0x40005000
#define NEW_PA 0x81330000
#define SENT_PA 0x81331000
#define PMM_VA 0x40009000
#define PMM_PX 0x81340000
#define PMM_PY 0x81341000
#define XPAGE1 0x81342000
#define XPAGE2 0x81343000

/* Stacks of the S dispatcher and the M hop handler, in the BRAM stack reserve. */
#define S_STACK 0x3c000
#define M_STACK 0x3a000
#define S_CANARY 0x3b800

#define SENTINEL 0x89abcdef01234567
#define GUARD 0x1badc0de1badc0de
#endif
