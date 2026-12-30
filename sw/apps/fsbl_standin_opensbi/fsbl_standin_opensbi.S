#    Copyright (c) 2026 John Goodacre.
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

# Stand-in for OpenSBI in the FSBL test image (hw/sim/native/flash_boot.py).
#
# The FSBL loads this payload from the OpenSBI partition of the SPI flash to
# DDR at 0x8000_0000, checks its CRC and jumps to it, as it does with the real
# fw_jump.bin. This program checks the registers the FSBL hands over:
#   a0 = 0 (the hart);
#   a1 = the device tree at 0x8220_0000, whose first word is the flattened
#        device tree's magic. In the purecap build a1 is a data capability for
#        the tree's 128 KiB slot: tagged, base 0x8220_0000, length 0x2_0000,
#        R and W, neither X nor ASR (sw/apps/fsbl/fsbl.c, frost_ptr).
# It then enters the U-Boot stand-in at 0x8020_0000 with a0 and a1 unchanged.
# Any failed check prints <<FAIL>> and stops.
#
# Every address is PC-relative, so the image runs wherever it is loaded; it
# is linked at 0 by the standard script and executed at 0x8000_0000. With the
# assembler symbol FROST_PURECAP (sw/common/standalone_asm_purecap.mk) it is
# purecap code: PCC is the root capability the FSBL jumps through, and the
# UART and string pointers are derived from it.

    .equ UART_TX, 0x40000000
    .equ DTB_ADDR, 0x82200000
    .equ DTB_SLOT_BYTES, 0x20000
    .equ UBOOT_ENTRY, 0x80200000
    .equ FDT_MAGIC_LE, 0xedfe0dd0       # 0xd00dfeed, stored big-endian
    # YPERMR bits (RV64Y with Zylg; sw/apps/rvy_directed/rvy_test.h).
    .equ PERM_W, 1 << 0
    .equ PERM_ASR, 1 << 16
    .equ PERM_X, 1 << 17
    .equ PERM_R, 1 << 18

    .ifdef FROST_PURECAP
    .macro PTR_LA rd, sym
    lly     \rd, \sym
    .endm
    .macro PTR_MV rd, rs
    ymv     \rd, \rs
    .endm
    .else
    .macro PTR_LA rd, sym
    la      \rd, \sym
    .endm
    .macro PTR_MV rd, rs
    mv      \rd, \rs
    .endm
    .endif

    .section .init
    .option push
    .option norelax
    .option norvc
    .globl _start

_start:
    mv      s2, a0                      # hand-off registers
    PTR_MV  s3, a1
    .ifdef FROST_PURECAP
    auipc   s0, 0                       # PCC, at the UART's address
    li      t0, UART_TX
    yaddrw  s0, s0, t0
    .else
    li      s0, UART_TX
    .endif
    PTR_LA  a0, msg_entered
    jal     ra, puts

    PTR_LA  s4, msg_bad_a0
    bnez    s2, fail
    PTR_LA  s4, msg_bad_a1
    li      t1, DTB_ADDR
    bne     s3, t1, fail                # the address (a capability's address)
    .ifdef FROST_PURECAP
    PTR_LA  s4, msg_bad_tag
    ytagr   t0, s3
    beqz    t0, fail
    PTR_LA  s4, msg_bad_bounds
    ybaser  t0, s3
    bne     t0, t1, fail
    ylenr   t0, s3
    li      t1, DTB_SLOT_BYTES
    bne     t0, t1, fail
    PTR_LA  s4, msg_bad_perms
    ypermr  t0, s3
    li      t1, PERM_R | PERM_W
    and     t2, t0, t1
    bne     t2, t1, fail
    li      t1, PERM_X | PERM_ASR
    and     t2, t0, t1
    bnez    t2, fail
    .endif
    PTR_LA  s4, msg_bad_dtb
    lwu     t0, 0(s3)                   # through a1 itself
    li      t1, FDT_MAGIC_LE
    bne     t0, t1, fail

    PTR_LA  a0, msg_ok
    jal     ra, puts

    .ifdef FROST_PURECAP
    auipc   t0, 0                       # the root, at the next stage's entry
    li      t1, UBOOT_ENTRY
    yaddrw  t0, t0, t1
    .else
    li      t0, UBOOT_ENTRY
    .endif
    mv      a0, s2
    PTR_MV  a1, s3
    jr      t0

fail:
    PTR_LA  a0, msg_fail
    jal     ra, puts
    PTR_MV  a0, s4
    jal     ra, puts
1:  wfi
    j       1b

# puts: print the NUL-terminated string at a0. Clobbers a0 and t0.
puts:
    lbu     t0, 0(a0)
    beqz    t0, 2f
    sb      t0, 0(s0)
    .ifdef FROST_PURECAP
    yaddi   a0, a0, 1
    .else
    addi    a0, a0, 1
    .endif
    j       puts
2:  ret

msg_entered:    .asciz "[OpenSBI stand-in] entered from the FSBL\n"
msg_ok:         .asciz "[OpenSBI stand-in] a0 and a1 OK\n"
msg_fail:       .asciz "<<FAIL>> [OpenSBI stand-in] "
msg_bad_a0:     .asciz "a0 is not 0\n"
msg_bad_a1:     .asciz "a1 is not the device tree's address\n"
msg_bad_tag:    .asciz "a1 has no tag\n"
msg_bad_bounds: .asciz "a1's bounds are not the device tree's slot\n"
msg_bad_perms:  .asciz "a1's permissions are not R and W without X or ASR\n"
msg_bad_dtb:    .asciz "no device tree at a1\n"

    .option pop
