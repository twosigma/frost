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


/* Physical map. Every page lies inside the 64 MiB backing shared by both tiers. The harness
 * tables occupy 0x81000000..0x81004fff and the result page 0x81113000. */
#include "../rva23_u_exec/trial.h"
#include "aplic.h"
#include "dma_engine.h"
#include "imsic.h"

#define PRIVPG 0x81102000ul /* private page, window 0 */
#define FLGO 0x81104000ul   /* flag page the alias starts on: poisoned */
#define FLGN 0x81105000ul   /* flag page the alias is retargeted to */
#define PAY 0x81106000ul    /* payload page: the 64-byte fill lands at +0x100 */
#define LRO 0x81108000ul    /* LR/SC page the invalid leaf used to name */
#define LRN 0x81109000ul    /* LR/SC page installed by the repair */
#define LRX 0x8110a000ul    /* guard page next to the repaired one */
#define DMAPG 0x40020000ul  /* physical page holding the DMA engine registers */
#define APLPG 0x4400c000ul  /* physical page of the supervisor-domain APLIC delivery registers */

#define FLAG 0x38ul /* flag doubleword within its page: the same 32-byte sector as NEIGHBOR+8 */
#define NEIGHBOR 0x30ul
#define FILL 0x100ul /* payload offset of the 64-byte fill */
#define LRPOS 0x40ul /* LR/SC doubleword within its page */

/* Virtual windows, one page each. Supervisor-only leaves carry no U bit. */
#define VA(i) (WINDOW + (i) * 4096ul)
#define W_FA 1  /* flag, alias A: retargeted */
#define W_FB 2  /* flag, alias B: stays on the old page */
#define W_PAY 4 /* payload */
#define W_LR 6  /* LR/SC page: invalid until the repair */
#define W_DMA 12
#define W_APL 13 /* supervisor-domain APLIC registers */
#define SO 0xc7ul
#define PARAMS (RESULT + 0x700ul)
#define IRQ_SEI ((1ul << 63) | 9)
#define IRQ_STI ((1ul << 63) | 5)
#define IRQ_LCOFI ((1ul << 63) | 13)
#define MIP_ALL 0x2220ul /* LCOFIP, SEIP and STIP */
#define STATUS_WORD 0x80000001u
#define PATTERN 0x11223340u
#define OLD_FLAG 0x0123456789abcdeful
#define GUARD 0x5aa5a55aa55a5aa5ul

extern char op_handoff[], op_handoff_rx[], op_lrsc_w[], op_lrsc_d[], op_round[], cont_s[], cont_u[],
    vtab[];
extern void dispatch_s(void);
