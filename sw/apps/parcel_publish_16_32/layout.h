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
#include "dma_engine.h"

#define PUBA 0x81100000ul /* interior code page */
#define PUBB 0x83fff000ul /* last page of the backing: +4092 is the last word */
#define PRIVPG 0x81102000ul
#define SCRATCH1 0x81103000ul
#define XPAGE1 0x81104000ul /* split instruction, first page */
#define XPAGE2 0x81105000ul /* split instruction, second page */
#define BLKPG 0x81106000ul  /* cache-block page, its successor is a guard */
#define ATTRPG 0x81108000ul /* page whose PBMT field is edited */
#define DOORP 0x81109000ul  /* doorbell payload */
#define DOORF 0x8110a000ul  /* doorbell flag */
#define STAGE 0x81200000ul  /* DMA source images, one 64-byte slot per trial */
#define VIEW 0x81201000ul   /* independent buffer for coherent DMA readbacks */
#define BIG2M 0x81400000ul  /* 2 MiB aligned region mapped by one mid-level leaf (slice 2) */
#define BIGDATA                                                                                    \
    0x81404000ul           /* page inside the 1 GiB leaf from the start of the backing (slice 2) */
#define DMAPG 0x40020000ul /* physical page holding the DMA engine registers */

/* Virtual windows, one page each, rewritten for every trial. */
#define VA(i) (WINDOW + (i) * 4096ul)
#define W_EXEC 2  /* RX alias of the published page */
#define W_WRITE 4 /* RW alias of the same page */
#define W_BLK 5
#define W_BLKNC 11 /* non-cacheable alias of the block page */
#define W_X1 6     /* RX, first half of a split instruction */
#define W_X2 7     /* second half, X revoked or restored */
#define W_X1W 8
#define W_X2W 9
#define W_ATTR 10
#define W_DMA 12
#define W_DOORP 13
#define W_DOORF 14
#define PARAMS (RESULT + 0x700ul)
#define SEED 0x5a00000000000000ul

extern char op_pubh[], op_pubw[], op_split[], op_hints[], op_door[], op_attr[], op_attr_flush[],
    op_ncload[], op_amo[], op_lr[], op_cbo_clean[], op_cbo_flush[], op_cbo_inval[], op_cbo_zero[],
    op_dma_ow[], op_dma_ww[], op_dma_full[];

static char *const cbo_ops[] = {op_cbo_clean, op_cbo_flush, op_cbo_inval, op_cbo_zero};
