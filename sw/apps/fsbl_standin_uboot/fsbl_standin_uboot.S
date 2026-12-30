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

# Stand-in for U-Boot in the FSBL test image (hw/sim/native/flash_boot.py).
#
# The FSBL loads this payload from the U-Boot partition of the SPI flash to
# DDR at 0x8020_0000 and checks its CRC; the OpenSBI stand-in enters it. It
# prints its marker and <<PASS>>, which ends the run, and then waits.
#
# PC-relative throughout, like the OpenSBI stand-in, so it runs where it is
# loaded; FROST_PURECAP selects the purecap build.

    .equ UART_TX, 0x40000000

    .section .init
    .option push
    .option norelax
    .option norvc
    .globl _start

_start:
    .ifdef FROST_PURECAP
    auipc   s0, 0                       # PCC, at the UART's address
    li      t0, UART_TX
    yaddrw  s0, s0, t0
    lly     a0, msg_pass
    .else
    li      s0, UART_TX
    la      a0, msg_pass
    .endif
1:  lbu     t0, 0(a0)
    beqz    t0, 2f
    sb      t0, 0(s0)
    .ifdef FROST_PURECAP
    yaddi   a0, a0, 1
    .else
    addi    a0, a0, 1
    .endif
    j       1b
2:  wfi
    j       2b

msg_pass:   .asciz "[U-Boot stand-in] entered from the OpenSBI stand-in\n<<PASS>>\n"

    .option pop
