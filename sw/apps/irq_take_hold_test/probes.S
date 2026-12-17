# Copyright 2026 Two Sigma Open Source, LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

    .section .text.probes, "ax"
    .option push
    .option norvc
    .balign 32
    .globl irq_lrsc_increment
    .globl irq_probe_sc
    .type irq_lrsc_increment, @function
irq_lrsc_increment:
    lr.d t0, (a0)
    addi t1, t0, 1
irq_probe_sc:
    sc.d a1, t1, (a0)
    mv a0, t0
    ret
    .size irq_lrsc_increment, . - irq_lrsc_increment

    .macro store_loop name, between
    .balign 32
    .globl \name
    .type \name, @function
\name:
1:  sw zero, 0(a0)
    \between
    j 1b
    .size \name, . - \name
    .endm

    store_loop irq_store_loop
    store_loop irq_store_nop_loop, nop
    store_loop irq_store_pair_loop, "sw zero, 0(a0)"

    .balign 4
    .globl irq_store_exit
    .type irq_store_exit, @function
irq_store_exit:
    ret
    .size irq_store_exit, . - irq_store_exit
    .option pop
