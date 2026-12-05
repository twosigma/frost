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

#ifndef POINTER_H
#define POINTER_H

/**
 * Pointers made from addresses.
 *
 * FROST's boot code and device accessors name memory and registers by address.
 * They make the pointer here, in one place, and say what it is for and how
 * much it covers:
 *
 *   frost_ptr(addr, len)       data, len bytes
 *   frost_mmio(addr, len)      device registers, len bytes
 *   frost_code_ptr(addr)       an entry point for the next boot stage
 *   FROST_SYMBOL_ADDRESS(sym)  the address of a linker-script symbol
 *
 * In the integer build an address is a pointer, so all of them are casts and
 * len is not used. In the RVY purecap build a pointer is a capability, and
 * purecap.h derives one with those bounds from the root capability.
 */

#include <stdint.h>

#ifdef __CHERI_PURE_CAPABILITY__
#include "purecap.h"
#else
#define frost_ptr(addr, len) ((void *) (uintptr_t) (addr))
#define frost_mmio(addr, len) ((volatile void *) (uintptr_t) (addr))
#define frost_code_ptr(addr) ((void *) (uintptr_t) (addr))
#define FROST_SYMBOL_ADDRESS(sym) ((unsigned long) (uintptr_t) &(sym))
#endif

#endif /* POINTER_H */
