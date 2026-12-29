// On success, capture registers, floating-point status, and final data.
// Print 32-bit hexadecimal signature words followed by <<PASS>>.
// On explicit failure, print <<FAIL>>. Both paths write tohost for Spike.
// Registers occupy 8 bytes each (XLEN=FLEN=64); the dump walks 32-bit words.

#define XSTORE sd
#define XB 8
#define FCSR_OFFSET (64*XB)
#define DATA_OFFSET (FCSR_OFFSET + 12)
#define DATA_BYTES 1024

// Wait for TX FIFO space, then send the byte in \reg.
// This clobbers t6. The success path saves t6 before printing.
// The failure path emits only its verdict.
.macro frost_torture_putc reg
1:
    lw t6, 0x28(a2)
    andi t6, t6, 1
    beqz t6, 1b
    sb \reg, 0(a2)
.endm

    .text
    // Guard: falling off the end of body code in .text fails.
    j _torture_test_fail
    .globl _torture_test_end
_torture_test_end:
    // Words 0..63 are GPRs, 64..127 are FPRs. Borrow the excluded AMO
    // address temporary x30/t5 to save x5 before using it as the dump base.
    la t5, _frost_torture_signature
    XSTORE x5, (5*XB)(t5)
    mv t0, t5
    XSTORE x0,  (0*XB)(t0)
    XSTORE x1,  (1*XB)(t0)
    XSTORE x2,  (2*XB)(t0)
    XSTORE x3,  (3*XB)(t0)
    XSTORE x4,  (4*XB)(t0)
    XSTORE x6,  (6*XB)(t0)
    XSTORE x7,  (7*XB)(t0)
    XSTORE x8,  (8*XB)(t0)
    XSTORE x9,  (9*XB)(t0)
    XSTORE x10, (10*XB)(t0)
    XSTORE x11, (11*XB)(t0)
    XSTORE x12, (12*XB)(t0)
    XSTORE x13, (13*XB)(t0)
    XSTORE x14, (14*XB)(t0)
    XSTORE x15, (15*XB)(t0)
    XSTORE x16, (16*XB)(t0)
    XSTORE x17, (17*XB)(t0)
    XSTORE x18, (18*XB)(t0)
    XSTORE x19, (19*XB)(t0)
    XSTORE x20, (20*XB)(t0)
    XSTORE x21, (21*XB)(t0)
    XSTORE x22, (22*XB)(t0)
    XSTORE x23, (23*XB)(t0)
    XSTORE x24, (24*XB)(t0)
    XSTORE x25, (25*XB)(t0)
    XSTORE x26, (26*XB)(t0)
    XSTORE x27, (27*XB)(t0)
    XSTORE x28, (28*XB)(t0)
    XSTORE x29, (29*XB)(t0)
    XSTORE x30, (30*XB)(t0)
    XSTORE x31, (31*XB)(t0)

    // Store the FP block after the integer block, 8 bytes per register.
    fsd f0,  (32*XB + 0)(t0)
    fsd f1,  (32*XB + 8)(t0)
    fsd f2,  (32*XB + 16)(t0)
    fsd f3,  (32*XB + 24)(t0)
    fsd f4,  (32*XB + 32)(t0)
    fsd f5,  (32*XB + 40)(t0)
    fsd f6,  (32*XB + 48)(t0)
    fsd f7,  (32*XB + 56)(t0)
    fsd f8,  (32*XB + 64)(t0)
    fsd f9,  (32*XB + 72)(t0)
    fsd f10, (32*XB + 80)(t0)
    fsd f11, (32*XB + 88)(t0)
    fsd f12, (32*XB + 96)(t0)
    fsd f13, (32*XB + 104)(t0)
    fsd f14, (32*XB + 112)(t0)
    fsd f15, (32*XB + 120)(t0)
    fsd f16, (32*XB + 128)(t0)
    fsd f17, (32*XB + 136)(t0)
    fsd f18, (32*XB + 144)(t0)
    fsd f19, (32*XB + 152)(t0)
    fsd f20, (32*XB + 160)(t0)
    fsd f21, (32*XB + 168)(t0)
    fsd f22, (32*XB + 176)(t0)
    fsd f23, (32*XB + 184)(t0)
    fsd f24, (32*XB + 192)(t0)
    fsd f25, (32*XB + 200)(t0)
    fsd f26, (32*XB + 208)(t0)
    fsd f27, (32*XB + 216)(t0)
    fsd f28, (32*XB + 224)(t0)
    fsd f29, (32*XB + 232)(t0)
    fsd f30, (32*XB + 240)(t0)
    fsd f31, (32*XB + 248)(t0)

    // Word 128 captures the body's accrued flags and rounding mode.
    csrr t1, fcsr
    sw t1, FCSR_OFFSET(t0)

    // Isolate flags that the random body might already have set. Word 129
    // must be clean after exact division, word 130 must retain DZ after
    // a divide by zero followed by an exact fused operation.
    csrwi fflags, 0
    li t1, 1
    fcvt.s.w f0, t1
    fcvt.s.w f1, zero
    fcvt.d.w f2, t1
    fdiv.s f0, f0, f0
    csrr t1, fflags
    sw t1, (FCSR_OFFSET + 4)(t0)
    fdiv.s f0, f0, f1
    fnmsub.d f2, f2, f2, f2
    csrr t1, fflags
    sw t1, (FCSR_OFFSET + 8)(t0)

    // Words 131..386 cover every byte of the generator's mutable data.
    // Adapted upstream programs without this block leave these words zero.
    .ifdef _torture_data
    la t1, _torture_data
    addi t2, t0, DATA_OFFSET
    addi t3, t1, DATA_BYTES
1:  lw t4, 0(t1)
    sw t4, 0(t2)
    addi t1, t1, 4
    addi t2, t2, 4
    bltu t1, t3, 1b
    .endif

    // Dump the signature over the UART
    la a0, _frost_torture_signature
    la a1, _frost_torture_signature_end
    li a2, 0x40000000

_frost_torture_sig_loop:
    bgeu a0, a1, _frost_torture_sig_done
    lw a3, 0(a0)

    // Print 32-bit word as 8 lowercase hex chars
    li a4, 28
_frost_torture_hex_loop:
    srl a5, a3, a4
    andi a5, a5, 0xf
    li a6, 10
    blt a5, a6, _frost_torture_hex_digit
    addi a5, a5, ('a' - 10)
    j _frost_torture_hex_out
_frost_torture_hex_digit:
    addi a5, a5, '0'
_frost_torture_hex_out:
    frost_torture_putc a5
    addi a4, a4, -4
    bge a4, zero, _frost_torture_hex_loop

    // Newline after each word
    li a5, '\n'
    frost_torture_putc a5
    addi a0, a0, 4
    j _frost_torture_sig_loop

_frost_torture_sig_done:
    // Print <<PASS>> marker
    li a2, 0x40000000
    li a5, '<'
    frost_torture_putc a5
    li a5, '<'
    frost_torture_putc a5
    li a5, 'P'
    frost_torture_putc a5
    li a5, 'A'
    frost_torture_putc a5
    li a5, 'S'
    frost_torture_putc a5
    li a5, 'S'
    frost_torture_putc a5
    li a5, '>'
    frost_torture_putc a5
    li a5, '>'
    frost_torture_putc a5
    li a5, '\n'
    frost_torture_putc a5

    // Signal completion via tohost (for Spike reference generation).
    // FROST does not monitor tohost, so on FROST this is a harmless store.
    la a0, tohost
    li a1, 1
    XSTORE a1, 0(a0)

_frost_torture_halt:
    j _frost_torture_halt

    .globl _torture_test_ecall
_torture_test_ecall:
    // Only live a7 == 93 is a valid ecall exit: a0 == 0 passes and any
    // nonzero a0 fails. Any other a7 fails so non-exit calls cannot pass.
    // Only t5 (x30) is clobbered, which _torture_test_end overwrites.
    li t5, 93
    bne a7, t5, _torture_test_fail
    bnez a0, _torture_test_fail
    j _torture_test_end

    .globl _torture_test_fail
_torture_test_fail:
    // Print <<FAIL>> marker without emitting a signature.
    li a2, 0x40000000
    li a5, '<'
    frost_torture_putc a5
    li a5, '<'
    frost_torture_putc a5
    li a5, 'F'
    frost_torture_putc a5
    li a5, 'A'
    frost_torture_putc a5
    li a5, 'I'
    frost_torture_putc a5
    li a5, 'L'
    frost_torture_putc a5
    li a5, '>'
    frost_torture_putc a5
    li a5, '>'
    frost_torture_putc a5
    li a5, '\n'
    frost_torture_putc a5

    // Signal failure via tohost (HTIF exit status 1 = (1 << 1) | 1 = 3).
    la a0, tohost
    li a1, 3
    XSTORE a1, 0(a0)

_frost_torture_fail_halt:
    j _frost_torture_fail_halt

    // tohost/fromhost for Spike. The cells are XLEN-wide, and tohost is
    // written with sd, because HTIF polls at XLEN width.
    .section .tohost, "aw", @progbits
    .align 3
    .globl tohost
tohost:     .dword 0
    .globl fromhost
fromhost:   .dword 0

    // Signature storage (layout above).
    .section .data
    .align 3
    .globl _frost_torture_signature
    .globl begin_signature
begin_signature:
_frost_torture_signature:
    .space DATA_OFFSET + DATA_BYTES
    .globl _frost_torture_signature_end
    .globl end_signature
_frost_torture_signature_end:
end_signature:
