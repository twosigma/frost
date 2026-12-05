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

/**
 * purecap.c: start-up support for the RVY purecap build (FROST_PURECAP=1).
 *
 * A purecap program reaches its globals and calls through function pointers by
 * way of capabilities held in memory (the capability table and any initialised
 * pointer variable). A memory image cannot carry tags, so the linker leaves a
 * record for each one in __cap_relocs and the program writes them itself before
 * main(). This file does that with the compiler's own cheri_init_globals.h.
 */

#ifdef __CHERI_PURE_CAPABILITY__

#include "purecap.h"

#include <cheri_init_globals.h>

void *frost_purecap_root;

/* Runs before any capability in memory is valid: it may use its arguments and
 * PCC-relative addresses only, which is what cheri_init_globals_3 does. Data
 * capabilities are bounded to their object without execute permission;
 * function pointers are sealed entry capabilities without write permission. */
void frost_purecap_init(void *root)
{
    cheri_init_globals_3(root, __builtin_cheri_program_counter_get(), root);
    frost_purecap_root = root;
}

#endif
