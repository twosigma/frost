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


/* Counter-enable probes run through the shared harness: U mode at the alias, S mode at the
 * physical address. Each reads one counter CSR and either stores it or takes the illegal-instruction
 * trap that ends the probe. */
    .macro leaf name
    .globl op_\name
op_\name:
    .endm

    leaf c3
site_c3:
    csrr t1, 0xc03
    sd t1, 0(a0)
    ret
    leaf c10
site_c10:
    csrr t1, 0xc0a
    sd t1, 0(a0)
    ret
    leaf c11
site_c11:
    csrr t1, 0xc0b
    sd t1, 0(a0)
    ret
    leaf ovf
site_ovf:
    csrr t1, 0xda0
    sd t1, 0(a0)
    ret
