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
RVV_COPY_OP(or t0, a0, a1)
RVV_COPY_OP(andi t0, t0, 7)
RVV_COPY_OP(beqz t0, 7f)
RVV_COPY_OP(addi a0, a0, 1)
RVV_COPY_OP(addi a1, a1, 1)
RVV_COPY_OP(li t2, 80)
RVV_COPY_OP(1: lbu t0, 0(a1))
RVV_COPY_OP(beqz t0, 8f)
RVV_COPY_OP(sb t0, 0(a0))
RVV_COPY_OP(addi a0, a0, 1)
RVV_COPY_OP(addi a1, a1, 1)
RVV_COPY_OP(addi t2, t2, -1)
RVV_COPY_OP(bnez t2, 1b)
RVV_COPY_OP(li t0, 47)
RVV_COPY_OP(j 2f)
RVV_COPY_OP(7:)
#define RVV_COPY_WORD()                  \
    RVV_COPY_OP(ld t0, 0(a1))            \
    RVV_COPY_OP(orc.b t1, t0)            \
    RVV_COPY_OP(not t1, t1)              \
    RVV_COPY_OP(bnez t1, 5f)             \
    RVV_COPY_OP(sd t0, 0(a0))            \
    RVV_COPY_OP(addi a0, a0, 8)          \
    RVV_COPY_OP(addi a1, a1, 8)
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
RVV_COPY_WORD()
#undef RVV_COPY_WORD
RVV_COPY_OP(li t0, 40)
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
RVV_COPY_OP(j 8f)
RVV_COPY_OP(5: ctz t2, t1)
RVV_COPY_OP(srli t2, t2, 3)
RVV_COPY_OP(beqz t2, 8f)
RVV_COPY_OP(6: sb t0, 0(a0))
RVV_COPY_OP(srli t0, t0, 8)
RVV_COPY_OP(addi a0, a0, 1)
RVV_COPY_OP(addi a1, a1, 1)
RVV_COPY_OP(addi t2, t2, -1)
RVV_COPY_OP(bnez t2, 6b)
RVV_COPY_OP(8: li a2, 0)
RVV_COPY_OP(9:)
