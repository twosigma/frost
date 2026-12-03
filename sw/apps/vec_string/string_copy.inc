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

// clang-format off

// a0/a1 are the current destination/source; return them at NUL with a2 = 0.
// The scalar front end owns the terminator store.
#define RVV_COPY_PREFIX(position)                    \
    RVV_COPY_OP(lbu t0, position(a1))                \
    RVV_COPY_OP(bnez t0, 1f)                         \
    RVV_COPY_OP(addi a0, a0, position)               \
    RVV_COPY_OP(addi a1, a1, position)               \
    RVV_COPY_OP(li a2, 0)                           \
    RVV_COPY_OP(j 9f)                               \
    RVV_COPY_OP(1: sb t0, position(a0))
RVV_COPY_PREFIX(1)
RVV_COPY_PREFIX(2)
RVV_COPY_PREFIX(3)
RVV_COPY_PREFIX(4)
RVV_COPY_PREFIX(5)
RVV_COPY_PREFIX(6)
RVV_COPY_PREFIX(7)
#undef RVV_COPY_PREFIX
RVV_COPY_OP(addi a0, a0, 8)
RVV_COPY_OP(addi a1, a1, 8)
RVV_COPY_OP(li t0, 120)
RVV_COPY_OP(2: vsetvli zero, t0, e8, m8, ta, ma)
RVV_COPY_OP(vle8ff.v v8, (a1))
RVV_COPY_OP(vmseq.vi v16, v8, 0)
RVV_COPY_OP(vfirst.m t2, v16)
RVV_COPY_OP(bgez t2, 3f)
RVV_COPY_OP(csrr t1, vl)
RVV_COPY_OP(vse8.v v8, (a0))
RVV_COPY_OP(add a1, a1, t1)
RVV_COPY_OP(add a0, a0, t1)
RVV_COPY_OP(li t0, 128)
RVV_COPY_OP(j 2b)
RVV_COPY_OP(3: beqz t2, 4f)
RVV_COPY_OP(vsetvli zero, t2, e8, m8, ta, ma)
RVV_COPY_OP(vse8.v v8, (a0))
RVV_COPY_OP(4: add a0, a0, t2)
RVV_COPY_OP(add a1, a1, t2)
RVV_COPY_OP(li a2, 0)
RVV_COPY_OP(9:)
