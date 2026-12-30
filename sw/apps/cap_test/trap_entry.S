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

// Trap entry for cap_test (RVY purecap): M-mode, or S-mode when the program
// is built as an application for U-Boot's "go". Runs on the interrupted stack,
// saves the caller-saved registers as capabilities, and resumes at the
// capability cap_test_trap() returns.

#ifdef FROST_PURECAP_APP
#define XCAUSE scause
#define XTVAL  stval
#define XEPC   sepc
#define XRET   sret
#else
#define XCAUSE mcause
#define XTVAL  mtval
#define XEPC   mepc
#define XRET   mret
#endif

    .text
    .balign 4
    .globl  cap_test_trap_entry
    .type   cap_test_trap_entry, @function
cap_test_trap_entry:
    yaddi   sp, sp, -256
    sy      ra, 0(sp)
    sy      t0, 16(sp)
    sy      t1, 32(sp)
    sy      t2, 48(sp)
    sy      a0, 64(sp)
    sy      a1, 80(sp)
    sy      a2, 96(sp)
    sy      a3, 112(sp)
    sy      a4, 128(sp)
    sy      a5, 144(sp)
    sy      a6, 160(sp)
    sy      a7, 176(sp)
    sy      t3, 192(sp)
    sy      t4, 208(sp)
    sy      t5, 224(sp)
    sy      t6, 240(sp)

    csrr    a0, XCAUSE
    csrr    a1, XTVAL
    csrr    a2, XEPC                // the whole capability
    call    cap_test_trap
    csrw    XEPC, a0                // the whole capability

    ly      ra, 0(sp)
    ly      t0, 16(sp)
    ly      t1, 32(sp)
    ly      t2, 48(sp)
    ly      a0, 64(sp)
    ly      a1, 80(sp)
    ly      a2, 96(sp)
    ly      a3, 112(sp)
    ly      a4, 128(sp)
    ly      a5, 144(sp)
    ly      a6, 160(sp)
    ly      a7, 176(sp)
    ly      t3, 192(sp)
    ly      t4, 208(sp)
    ly      t5, 224(sp)
    ly      t6, 240(sp)
    yaddi   sp, sp, 256
    XRET
    .size   cap_test_trap_entry, . - cap_test_trap_entry
