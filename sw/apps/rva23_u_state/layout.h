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

#ifndef RVA23_STATE_H
#define RVA23_STATE_H
#include "../rva23_u_exec/trial.h"

#define BANK DATA(0x81200000ul)
#define TAG (1ul << 63)
#define HIGH (1ul << 50)
#define PRIVATE(j) (FRAME0 + (j) * 0x40000ul)
#define STACK(j) (RESULT + (j) * 0x40000ul)
extern void save_all(volatile word *bank);
extern void restore_all(volatile word *bank, volatile word *csrs);
extern word clobber(void);
extern char op_spin[], op_cooperate[], site_yield[], site_exit[], spin_begin[], spin_end[];
extern char op_load[], op_gate0[], op_gate1[], op_gate2[], op_vector[], op_vfp[], op_fp[];
extern char op_dirty[], site_dirty[];
volatile word delay, deadline;

static inline void disarm(void)
{
    csr_clear(sie, 32);
    csr_write(0x14d, ~0ul);
    for (unsigned i = 0; i < 4096 && (csr_read(sip) & 32); ++i) {
    }
    require(!(csr_read(sip) & 32));
    delay = 0;
}

static inline void frame_evidence(const volatile struct frame *f)
{
    for (unsigned i = 0; i < 10; ++i)
        evidence((&f->cause)[i]);
}
#endif
