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

#include "consts.h"
#include "return.inc"

    .section .text.users,"ax"
    .option push
    .option norelax
    .option norvc
    .option arch, +v
    .balign 4096
    .globl u_begin, u_done, u_end
u_begin:
u_done:
    ecall
    j .
#include "ops.inc"
    .balign 4096
u_end:
    .option pop
#ifndef RVA23_REFERENCE
#include "../rva23_u_exec/markers.inc"
#endif
