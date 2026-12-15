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

/* The marker is outside the FSBL probes and clears. Corrupt the already
 * executed firmware entry, clean both lines to DDR and reboot once. */
.section .text
.globl _start
_start:
    li t0, MARKER
    li t1, KEEP
    lwu t2, 0(t0)
    beq t1, t2, rebooted
    bnez t2, fail
    li t3, 0x80000000
    li t4, POISON
    sw t1, 0(t0)
    sw t4, 0(t3)
    fence rw, rw
    cbo.flush (t0)
    cbo.flush (t3)
    fence rw, rw
    lwu t2, 0(t0)
    bne t2, t1, fail
    lwu t2, 0(t3)
    bne t2, t4, fail
    li t0, 0x4002f000
    li t1, 0x7777
    sw t1, 0(t0)
1:  j 1b
fail:
    li t1, '!'
    j report
rebooted:
    li t1, 'K'
report:
    li t0, 0x40000000
    sb t1, 0(t0)
    li t1, 10
    sb t1, 0(t0)
1:  j 1b
