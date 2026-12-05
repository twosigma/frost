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

/**
 * Hello world: UART and cycle-counter smoke test.
 *
 * Prints a greeting once a second and reports the cycle-counter delta.
 * The periodic simulation case supplies a shorter period in CPU cycles.
 */

#include <stdint.h>

#include "timer.h"
#include "uart.h"

#ifndef HELLO_WORLD_PERIOD_TICKS
#define HELLO_WORLD_PERIOD_TICKS FPGA_CPU_CLK_FREQ
#endif

#ifdef FROST_PURECAP_APP
/* Started from the U-Boot prompt with "go": greet once and return to it. */
int main(int argc, char **argv)
{
    uart_printf("Frost: Hello, world! (%s, %d argument%s)\n",
                argc > 0 ? argv[0] : "?",
                argc,
                argc == 1 ? "" : "s");
    return 0;
}
#else
int main(void)
{
    uint32_t timer_value_last_iteration = read_timer();
    uint32_t seconds_elapsed = 0;

    for (;;) {
        uart_printf("[%6lu s] Frost: Hello, world!\n", (unsigned long) seconds_elapsed);

        delay_ticks(HELLO_WORLD_PERIOD_TICKS);

        uint32_t timer_value_now = read_timer();
        uint32_t timer_ticks_delta = timer_value_now - timer_value_last_iteration;
        timer_value_last_iteration = timer_value_now;
        ++seconds_elapsed;

        uart_printf("Δticks = %lu (expect ≈ %u)\n",
                    (unsigned long) timer_ticks_delta,
                    (unsigned) HELLO_WORLD_PERIOD_TICKS);
    }
}
#endif
