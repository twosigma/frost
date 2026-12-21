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

/* Counter bodies run in Bare mode under machine-mode launches, so the only pages this program
 * needs are the harness tables (0x81000000..0x81004fff) and its result page 0x81113000, which the
 * U-mode probes of case 710 use through the shared harness. */
#ifndef RETIRE_LAYOUT_H
#define RETIRE_LAYOUT_H
#include "../rva23_u_exec/trial.h"

#define PRIVPG 0x81102000ul
#define MENV 0xf0ul

/* Counter, event and enable fields. */
#define OF (1ul << 63)
#define MINH (1ul << 62)
#define SINH (1ul << 61)
#define UINH (1ul << 60)
#define LCOFIP 0x2000ul
#define FROZEN 0x7fdul /* every implemented inhibit bit set */
#define RUN 0x3f5ul    /* FROZEN with counters 3 and 10 released */
#define RUN10 0x3fdul  /* FROZEN with counter 10 released */

/* One 16-word snapshot per launch, in the order the checker expects. */
#define SNAP_WORDS 16

extern char q7_body_wrap[], q7_body_ovf[], q7_body_clr[], q7_body_svc[], q7_body_sen[];
extern char q7_body_topei[];
extern char q7_svc_vec[];
extern char op_c3[], op_c10[], op_c11[], op_ovf[];
extern void q7_launch(word body, word mpp);
extern volatile word q7_area[10];

/* Matched-timing windows: five chains, an operand block of 16 words and an 18-word collection
 * block. */
extern char q7a_xa[], q7a_mx[], q7a_va[], q7a_vm[], q7a_vs[];
extern void q7a_launch(word body, volatile word *ops, word vector);
extern void q7a_collect(volatile word *out);
extern volatile word q7a_ops[16], q7a_out[18];
#endif
