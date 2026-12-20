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

/* A probe ends at its first delegated trap. The S vector issues exactly
 * one ECALL to M. Both frames live outside U mappings. No C runs on a
 * faulting stack. A second entry before recovery takes the failure path. */
    .text
    .option push
    .option norelax
    .option norvc
    .option arch, +v

    .macro capture mode
    csrrw sp, \mode\()scratch, sp
    beqz sp, .Lrecursive
    sd t0, 40(sp)
    csrrw t0, \mode\()scratch, zero
    sd t0, 16(sp)
    .irp n,1,3,4,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30,31
    sd x\n, 8*\n(sp)
    .endr
    csrr t0, \mode\()cause
    sd t0, 256(sp)
    csrr t0, \mode\()epc
    sd t0, 264(sp)
    csrr t0, \mode\()tval
    sd t0, 272(sp)
    csrr t0, \mode\()status
    sd t0, 280(sp)
    li t1, 0x6000
    and t1, t0, t1
    beqz t1, 1f
    frcsr t1
    sd t1, 288(sp)
1:  andi t1, t0, 0x600
    beqz t1, 2f
    csrr t1, vstart
    sd t1, 296(sp)
    csrr t1, vl
    sd t1, 304(sp)
    csrr t1, vtype
    sd t1, 312(sp)
    csrr t1, vcsr
    sd t1, 320(sp)
    csrr t1, vlenb
    sd t1, 328(sp)
2:
    .endm

    .globl enter, s_vector, m_vector, return_m, s_done
    .balign 4
enter:
    addi sp, sp, -144
    sd ra, 0(sp)
    sd gp, 8(sp)
    sd tp, 16(sp)
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11
    sd s\n, 24+8*\n(sp)
    .endr
    csrr t0, stvec
    sd t0, 120(sp)
    csrr t0, sscratch
    sd t0, 128(sp)
    csrr t0, sstatus
    sd t0, 136(sp)
    lla t0, .Lstack
    sd sp, 0(t0)
    lla t0, m_frame
    csrw mscratch, t0
    lla t0, s_frame
    csrw sscratch, t0
    li t0, 0x1900
    csrc mstatus, t0
    li t0, 0x800
    csrs mstatus, t0
    lla t0, .Lsupervisor
    csrw mepc, t0
    mret
.Lsupervisor:
    lla t0, s_vector
    csrw stvec, t0
    bnez a5, .Ls_probe
    csrw sepc, a4
    lla ra, u_done
    li t0, 0x100000000
    add ra, ra, t0
    li sp, 0x40002000
    sret
.Ls_probe:
    lla ra, s_done
    jr a4
s_done:
    ebreak
s_vector:
    capture s
return_m:
    ecall
.Lrecursive:
    li sp, 0x40000
    call recursive_trap
    j .
m_vector:
    capture m
    lla t0, .Lresume
    csrw mepc, t0
    li t0, 0x1800
    csrs mstatus, t0
    mret
.Lresume:
    lla sp, .Lstack
    ld sp, 0(sp)
    ld ra, 0(sp)
    ld gp, 8(sp)
    ld tp, 16(sp)
    .irp n,0,1,2,3,4,5,6,7,8,9,10,11
    ld s\n, 24+8*\n(sp)
    .endr
    ld t0, 120(sp)
    csrw stvec, t0
    ld t0, 128(sp)
    csrw sscratch, t0
    ld t0, 136(sp)
    csrw sstatus, t0
    addi sp, sp, 144
    ret
    .bss
    .balign 16
.Lstack:
    .zero 8
    .option pop
