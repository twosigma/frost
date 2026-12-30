//    Copyright (c) 2026 John Goodacre.
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

// The RVY purecap form of the low-BRAM stub that frost_boot_image.py writes for a
// DDR-preloaded boot ("li a0, 0; li a1, <DTB>; li t0, <fw_jump>; jr t0"), with the
// register contract of the purecap FSBL's hand-off (sw/apps/fsbl/fsbl.c): OpenSBI
// at 0x8000_0000 entered through the root capability taken from PCC, a0 = hart 0,
// a1 = a data capability for the 64 KiB device-tree slot at DTB_ADDRESS. Assembled
// by uboot_boot.py with -DDTB_ADDRESS=<address>.

    .section .text.start, "ax"
    .globl  _start
_start:
    auipc   t0, 0
    yaddrw  t0, t0, zero            // the root: PCC at reset
    li      t1, DTB_ADDRESS
    yaddrw  a1, t0, t1
    li      t1, 0x10000
    ybndsw  a1, a1, t1
    li      t1, __CHERI_CAP_PERMISSION_EXECUTE__ | __CHERI_CAP_PERMISSION_ACCESS_SYSTEM_REGISTERS__
    ypermc  a1, a1, t1
    li      t1, 0x80000000
    yaddrw  t0, t0, t1
    li      a0, 0
    jr      t0
