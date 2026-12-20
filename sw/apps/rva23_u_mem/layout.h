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

#include "../rva23_u_exec/trial.h"
#include "dma_engine.h"

#define SRC 0x81120000ul
#define DST 0x81121000ul
#define BLOCK (FRAME0 + 128)
#define EXEC (WINDOW + 0x2000)
#define WRITE (WINDOW + 0x4000)
#define LOW 0x1b000ul
#define FIXED 0xfedcba9876543210ul
#define A(name) extern char op_##name[]
A(half);
A(word);
A(double);
A(single);
A(vload);
A(vstore);
A(denied);
A(swapw);
A(swapd);
A(addw);
A(addd);
A(xorw);
A(xord);
A(andw);
A(andd);
A(orw);
A(ord);
A(minw);
A(mind);
A(maxw);
A(maxd);
A(minuw);
A(minud);
A(maxuw);
A(maxud);
A(lrw);
A(lrd);
A(twice);
A(badlr);
A(badsc);
A(badamo);
A(wait);
A(alias);
A(zero);
A(clean);
A(flush);
A(inval);
A(hints);
A(publish);
A(copy);
A(fill);
A(fetch);

static char *const ops[] = {
    op_half,    op_word,   op_double, op_double, op_single, op_vload, op_vstore, op_double,
    op_denied,  op_denied, op_swapw,  op_swapd,  op_addw,   op_addd,  op_xorw,   op_xord,
    op_andw,    op_andd,   op_orw,    op_ord,    op_minw,   op_mind,  op_maxw,   op_maxd,
    op_minuw,   op_minud,  op_maxuw,  op_maxud,  op_lrw,    op_lrd,   op_twice,  op_badlr,
    op_badsc,   op_badamo, op_wait,   op_alias,  op_zero,   op_zero,  op_zero,   op_zero,
    op_clean,   op_flush,  op_inval,  op_inval,  op_zero,   op_flush, op_inval,  op_hints,
    op_publish, op_copy,   op_fill,   op_fetch};
