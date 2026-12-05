# Copyright (c) 2026 John Goodacre.
#
# Fetch-alignment probe: an 8 KiB straight-line stream of independent 32-bit
# operations, in cached DDR and in low BRAM, entered at an even word, an odd
# word, the last word of a line, and halfword offsets 28 and 30 (a 32-bit
# instruction crossing the line from hw[1] of the line's last word).
SRC_C := ../../lib/src/uart.c main.c
EXTRA_ASM_SRC := streams.S
include ../../common/common.mk
