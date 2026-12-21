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

/* Physical map. Every page lies inside the 64 MiB backing shared by both tiers. Each root owns a
 * 64 KiB stride: the five harness pages, then a 2 MiB-leaf table, an L0 table for the stable
 * instruction/data pair and a neighbor L0 table. The shared constants are in consts.h. */
#ifndef WALK_LAYOUT_H
#define WALK_LAYOUT_H
#include "../rva23_u_exec/trial.h"
#include "consts.h"

/* Every address below is a plain number: widen it before it becomes a pointer. */
#undef DATA
#define DATA(pa) ((volatile word *) (word) (pa))

#define RT(j) (0x81000000ul + 0x10000ul * (j))
#define SATP(root, asid) ((8ul << 60) | ((word) (asid) << 44) | ((word) (root) >> 12))
#define PRIVPG 0x81102000ul
#define PARAMS (RESULT + 0x700ul)
#define LIST (PARAMS + 0x100ul)
#define SEED 0x5a00000000000000ul
#define MENV 0xf0ul
#define PBMTE (1ul << 62)
#define ADUE (1ul << 61)
/* One record: header, 20 frame words and the case words. */
#define REC(n) (16 + 8 * (20 + (n)))

extern char op_roots[], op_mode[], op_napot_read[], op_napot_change[], op_napot_local[];
extern char op_ad_load[], op_ad_store[], op_nested[], op_split[], op_tag[], op_deny[];
extern word mm_round(void);
#if RVA23_SLICE == 2
extern char op_inval_0[], op_inval_1[], op_inval_2[], op_inval_3[];
extern char op_inval_4[], op_inval_5[], op_inval_6[], op_inval_7[];
#endif
#endif
