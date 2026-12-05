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

/*
 *    Copyright (c) 2026 John Goodacre.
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

#ifndef PURECAP_H
#define PURECAP_H

/**
 * Pointers made from addresses, RVY purecap build (FROST_PURECAP=1). pointer.h
 * includes this file in place of its casts.
 *
 * A purecap pointer is a capability, and one for a given address has to be
 * derived from an existing capability that covers it. The purecap startup code
 * keeps the root capability it was entered with; the functions here derive
 * from it:
 *
 *   frost_ptr(addr, len)       data: read/write, bounded to len, not executable
 *   frost_mmio(addr, len)      device registers: as frost_ptr, and no
 *                              capability may be loaded or stored through it
 *   frost_code_ptr(addr)       an entry point for the next boot stage: the root
 *                              itself at addr (see frost_purecap_root)
 */

#include <stddef.h>

/* The root capability: whole address space, every permission. Set once by the
 * startup code before main(). */
extern void *frost_purecap_root;

/* Startup hook called by crt0_purecap.S with the root in PCC's place. */
void frost_purecap_init(void *root);

#define FROST_PURECAP_NO_EXEC                                                                      \
    (__CHERI_CAP_PERMISSION_EXECUTE__ | __CHERI_CAP_PERMISSION_ACCESS_SYSTEM_REGISTERS__)

static inline __attribute__((always_inline)) void *frost_ptr(unsigned long addr, size_t len)
{
    void *p = __builtin_cheri_address_set(frost_purecap_root, addr);
    p = __builtin_cheri_perms_and(p, ~(size_t) FROST_PURECAP_NO_EXEC);
    return __builtin_cheri_bounds_set(p, len);
}

static inline __attribute__((always_inline)) volatile void *frost_mmio(unsigned long addr,
                                                                       size_t len)
{
    void *p = __builtin_cheri_address_set(frost_purecap_root, addr);
    p = __builtin_cheri_perms_and(
        p, ~(size_t) (FROST_PURECAP_NO_EXEC | __CHERI_CAP_PERMISSION_CAPABILITY__));
    return __builtin_cheri_bounds_set(p, len);
}

static inline __attribute__((always_inline)) void *frost_code_ptr(unsigned long addr)
{
    return __builtin_cheri_address_set(frost_purecap_root, addr);
}

/* Address of a linker-script symbol. An absolute symbol has no object behind
 * it, so the linker gives it no capability: its table entry holds the address
 * without a tag. */
#define FROST_SYMBOL_ADDRESS(sym) ((unsigned long) __builtin_cheri_address_get(&(sym)))

#endif /* PURECAP_H */
