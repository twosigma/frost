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

#include "../rva23_u_state/layout.h"
#define VA_F (WINDOW + 0x5000)
#define FETCH0 0x81114000ul
#define FETCH1 0x81115000ul
#define X8 0x8877665544332208ul
#define X9 0x9988776655443309ul
#define BOX 0xffffffff3e800000ul
#define SRC(i) (0x3c000000u + 17u * (i))
#define DEST(i) (0xa5000000u + (i))
#define STALE(i) (0x9d000000u + (i))
#define WORD32(a) (*(volatile uint32_t *) (a))
#define V(r, i) WORD32((word) (BANK + 32) + (r) * 32 + 4 * (i))
#define GROUPS (DELEG | 0x1000)
extern char u_done[], op_breakpoint[], op_illegal[], op_reserved[], op_csr[], op_read[], op_write[],
    op_split[], op_supervisor[];
extern char op_load[], op_store[], op_retry_load[], op_retry_store[], op_prefix[], op_fof[],
    op_stride[];
extern char site_illegal[], site_breakpoint[], site_reserved[], site_csr[], site_retry_load[],
    site_retry_store[], site_stride[], after_stride[], wait_end[], success[], split_code[];
extern char op_mop[], op_addi[], op_rm5[], op_rm6[], op_dyn[], op_type[], op_alu[];
extern void calibrate(word *times, word base), prepare_mask(void);
extern void timed_arm(word ticks) __attribute__((noreturn));
extern word mask_byte(void);

static char *const ops[] = {
    u_done,        op_breakpoint,  op_illegal,    op_reserved, op_csr,   op_read,   op_write,
    op_illegal,    op_split,       op_supervisor, op_load,     op_store, op_load,   op_load,
    op_retry_load, op_retry_store, op_prefix,     op_fof,      op_fof,   op_stride, op_mop,
    op_addi,       op_rm5,         op_rm6,        op_dyn,      op_dyn,   op_dyn,    op_dyn,
    op_type,       op_type,        op_alu};
