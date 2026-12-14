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

// Startup for the RVY purecap build (FROST_PURECAP=1).
//
// Entry contract: M-mode, PCC is the root capability (the reset value, or the
// hand-off from the previous boot stage): unsealed, whole address space, all
// permissions. No other register is assumed to hold a capability, and no
// memory is assumed to hold a tag: every tag this program uses is created
// below.
//
// With FROST_PURECAP_APP the program is instead an application started from
// the U-Boot prompt with "go" (S-mode, entered as entry(argc, argv) through
// the root capability, on U-Boot's stack). It then keeps U-Boot's ra, sp, gp,
// tp, callee-saved registers and stvec, runs on its own stack, passes argc
// and argv to main, and returns main's value to U-Boot.
//
// With FROST_PURECAP_HYBRID the design is the Zyhybrid one, which resets in
// integer pointer mode with Y disabled below M: the program first enters
// capability pointer mode and enables Y for S and U, as the hybridcap
// directed programs do (rvy_test.h, RVY_HYBRID_ENTRY).
//
// Order: derive the root from PCC; continue under the root without write
// permission, the capability function pointers are made from; a stack
// capability bounded to the stack region without execute permission; copy
// the load images of .data.rel.ro (which holds the capability table, untagged
// in its ROM image) and .data, laid out alike in ROM and RAM; zero .bss; let
// frost_purecap_init() write the capabilities named by __cap_relocs and keep
// the root for the device accessors; call main.

    .section .init, "ax"
    .globl  _start
    .type   _start, @function

_start:
#ifdef FROST_PURECAP_HYBRID
    ymodeswy
    li      t0, 1 << 9              // menvcfg.Y and senvcfg.Y
    csrs    0x30a, t0               // menvcfg
    csrs    0x10a, t0               // senvcfg
#endif
#ifdef FROST_PURECAP_APP
    // Keep the caller's context on the caller's stack. Slot 0 is its stvec.
    yaddi   sp, sp, -272
    sy      ra, 16(sp)
    sy      gp, 32(sp)
    sy      tp, 48(sp)
    sy      s0, 64(sp)
    sy      s1, 80(sp)
    sy      s2, 96(sp)
    sy      s3, 112(sp)
    sy      s4, 128(sp)
    sy      s5, 144(sp)
    sy      s6, 160(sp)
    sy      s7, 176(sp)
    sy      s8, 192(sp)
    sy      s9, 208(sp)
    sy      s10, 224(sp)
    sy      s11, 240(sp)
    csrr    t0, stvec               // the whole capability
    sy      t0, 0(sp)
    ymv     s2, sp                  // callee-saved: survive main()
    ymv     s3, a0
    ymv     s4, a1
#endif
    auipc   s0, 0                   // PCC
    yaddrw  s0, s0, zero            // root: same authority, address 0

    // From here on, run under the capability every function pointer carries:
    // frost_purecap_init (cheri_init_globals.h) makes them from PCC without
    // write permission. A jump through a capability with other metadata than
    // PCC's changes PCC, which the core does at commit, with a pipeline
    // flush; under the root every call and every return through a function
    // pointer would be one. The root stays in s0, for data; PCC-relative
    // capabilities (AUIPC, lly) can no longer write.
    li      t0, __CHERI_CAP_PERMISSION_WRITE__
    ypermc  t0, s0, t0
    lly     t1, 8f
    yaddrw  t0, t0, t1
    jr      t0
8:  lly     s1, 90f                 // link-time addresses, in this section

    // Stack: [__stack_base, _stack_top), exact bounds, no execute and no
    // system-register permission.
    ld      t0, 0(s1)
    ld      t1, 8(s1)
    sub     t1, t1, t0
    yaddrw  sp, s0, t0
    ybndsw  sp, sp, t1
    yadd    sp, sp, t1
    li      t0, __CHERI_CAP_PERMISSION_EXECUTE__ | __CHERI_CAP_PERMISSION_ACCESS_SYSTEM_REGISTERS__
    ypermc  sp, sp, t0

    // Copy .data.rel.ro and .data from their load address, in one loop: the
    // linker script spaces their load images as in RAM, and aligns both ends
    // to 16 bytes.
    ld      t0, 16(s1)
    ld      t1, 24(s1)
    ld      t2, 32(s1)
    yaddrw  t0, s0, t0
    yaddrw  t1, s0, t1
1:  bgeu    t1, t2, 2f
    ld      t3, 0(t0)
    sd      t3, 0(t1)
    yaddi   t0, t0, 8
    yaddi   t1, t1, 8
    j       1b

    // Zero .sbss and .bss, then .ddr_bss (equal bounds skip a loop).
2:  ld      t0, 40(s1)
    ld      t1, 48(s1)
    yaddrw  t0, s0, t0
3:  bgeu    t0, t1, 4f
    sd      zero, 0(t0)
    yaddi   t0, t0, 8
    j       3b

4:  ld      t0, 56(s1)
    ld      t1, 64(s1)
    yaddrw  t0, s0, t0
5:  bgeu    t0, t1, 6f
    sd      zero, 0(t0)
    yaddi   t0, t0, 8
    j       5b

6:  ymv     a0, s0
    call    frost_purecap_init

#ifdef FROST_PURECAP_APP
    ymv     a0, s3
    ymv     a1, s4
    call    main

    // Back to the caller with main's value in a0.
    ymv     sp, s2
    ly      t0, 0(sp)
    csrw    stvec, t0               // the whole capability
    ly      ra, 16(sp)
    ly      gp, 32(sp)
    ly      tp, 48(sp)
    ly      s0, 64(sp)
    ly      s1, 80(sp)
    ly      s2, 96(sp)
    ly      s3, 112(sp)
    ly      s4, 128(sp)
    ly      s5, 144(sp)
    ly      s6, 160(sp)
    ly      s7, 176(sp)
    ly      s8, 192(sp)
    ly      s9, 208(sp)
    ly      s10, 224(sp)
    ly      s11, 240(sp)
    yaddi   sp, sp, 272
    ret
#else
    li      a0, 0
    li      a1, 0
    call    main

    // main() is not expected to return; spin here if it does.
7:  j       7b
#endif

    .balign 8
90: .dword  __stack_base
    .dword  _stack_top
    .dword  __data_load_start
    .dword  __data_start
    .dword  __data_end
    .dword  __sbss_start
    .dword  __bss_end
    .dword  __ddr_bss_start
    .dword  __ddr_bss_end

    .size   _start, . - _start
