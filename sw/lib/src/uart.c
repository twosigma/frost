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
 * uart.c: console I/O over the memory-mapped UART, with a small printf.
 *
 * See uart.h for conversions and limits. %f truncates its last digit.
 * Input is polled; uart_getline provides line editing.
 */

#include "uart.h"
#include "mmio.h"

#include <stdarg.h>

/* ------------------------------------------------------------------------- */
/* basic helpers                                                             */
/* ------------------------------------------------------------------------- */

#ifdef __CHERI_PURE_CAPABILITY__
/* RVY purecap build: mmio.h derives a register's capability from the root at
 * every access, two capability loads and three capability instructions that
 * the access waits for. Every byte reads the status register and writes the
 * data register, so their capabilities are derived once and kept.
 *
 * With the capabilities kept, uart_putchar's body is larger than the integer
 * build's. A program built for size (-Os, which defines __OPTIMIZE_SIZE__:
 * the boot ROM and the FSBL, read from SPI flash at about 180 cycles a byte)
 * calls it; any other program may inline it at each of uart_printf's call
 * sites, which prints faster. */
#ifdef __OPTIMIZE_SIZE__
#define UART_PUTCHAR_ATTR __attribute__((noinline))
#else
#define UART_PUTCHAR_ATTR
#endif
static volatile uint8_t *uart_tx_reg;
static volatile mmio_u32_t *uart_tx_status_reg;

static void uart_tx_regs_derive(void)
{
    uart_tx_reg = &UART_TX;
    uart_tx_status_reg = &UART_TX_STATUS;
}

UART_PUTCHAR_ATTR void uart_putchar(char c)
{
    if (!uart_tx_reg)
        uart_tx_regs_derive();
    volatile uint8_t *tx = uart_tx_reg;
    volatile mmio_u32_t *status = uart_tx_status_reg;
    /* Send CR before LF for terminals that expect CR+LF line endings */
    if (c == '\n') {
        while (!(*status & 1))
            ;
        *tx = (uint8_t) '\r';
    }
    while (!(*status & 1))
        ;
    *tx = (uint8_t) c;
}

int uart_tx_ready(void)
{
    if (!uart_tx_reg)
        uart_tx_regs_derive();
    return (*uart_tx_status_reg & 1) != 0;
}
#else
void uart_putchar(char c)
{
    /* Send CR before LF for terminals that expect CR+LF line endings */
    if (c == '\n') {
        while (!uart_tx_ready())
            ;
        UART_TX = (uint8_t) '\r';
    }
    while (!uart_tx_ready())
        ;
    UART_TX = (uint8_t) c;
}

int uart_tx_ready(void)
{
    return (UART_TX_STATUS & 1) != 0;
}
#endif

void uart_puts(const char *s)
{
    while (*s)
        uart_putchar(*s++);
}

static void uart_put_padding(int count, char c)
{
    while (count-- > 0)
        uart_putchar(c);
}

static int uart_decimal_digits(unsigned long long val)
{
    int digits = 1;
    while (val >= 10) {
        val /= 10;
        digits++;
    }
    return digits;
}

/* Unsigned decimal printer shared by every unsigned width. */
static void uart_put_unsigned_decimal_raw(unsigned long long val)
{
    char buf[20]; /* Buffer fits max value: 18,446,744,073,709,551,615 */
    int count = 0;

    if (val == 0) {
        uart_putchar('0');
        return;
    }

    /* Extract digits in reverse order (least significant first) */
    while (val && count < (int) sizeof(buf)) {
        buf[count++] = (char) ('0' + (val % 10));
        val /= 10;
    }

    while (--count >= 0)
        uart_putchar(buf[count]);
}

static void uart_put_unsigned_decimal(unsigned long long value, int width, int zero_pad)
{
    uart_put_padding(width - uart_decimal_digits(value), zero_pad ? '0' : ' ');
    uart_put_unsigned_decimal_raw(value);
}

/* Signed decimal printer. Negates via -(value + 1) + 1 so the most-negative value
 * does not overflow, and places zero padding after the sign. */
static void uart_put_signed_decimal(long long value, int width, int zero_pad)
{
    int negative = value < 0;
    unsigned long long magnitude =
        negative ? (unsigned long long) (-(value + 1LL)) + 1ULL : (unsigned long long) value;
    int padding = width - uart_decimal_digits(magnitude) - negative;

    if (!zero_pad)
        uart_put_padding(padding, ' ');
    if (negative)
        uart_putchar('-');
    if (zero_pad)
        uart_put_padding(padding, '0');
    uart_put_unsigned_decimal_raw(magnitude);
}

/* Print val in hex, zero-padded to at least ndigits digits. ndigits must not
 * exceed 16, the size of buf. */
static void uart_put_hex(unsigned long long val, int ndigits, int uppercase)
{
    char buf[16];
    int i = 0;

    /* Extract hex digits in reverse order (least significant first) */
    do {
        unsigned d = val & 0xF;
        buf[i++] = (d < 10) ? ('0' + d) : (uppercase ? 'A' : 'a') + d - 10;
        val >>= 4;
    } while (val && i < (int) sizeof(buf));

    while (i < ndigits)
        buf[i++] = '0';

    while (i--)
        uart_putchar(buf[i]);
}

static int uart_hex_digits(unsigned long long value)
{
    int digits = 1;
    while (value >>= 4) {
        digits++;
    }
    return digits;
}

#if UART_PRINTF_ENABLE_FLOAT
static void uart_put_float(double value, int precision)
{
    if (value != value) {
        uart_puts("nan");
        return;
    }
    if (value > 0x1.fffffffffffffp1023) {
        uart_puts("inf");
        return;
    }
    if (value < -0x1.fffffffffffffp1023) {
        uart_puts("-inf");
        return;
    }

    /* Converting a floating value outside the unsigned long long range to an
     * integer is undefined in C, so magnitudes of 2^64 or more print as "ovf"
     * or "-ovf". */
    if (value >= 0x1p64) {
        uart_puts("ovf");
        return;
    }
    if (value <= -0x1p64) {
        uart_puts("-ovf");
        return;
    }

    double fval = value;

    if (precision < 0)
        precision = 6;

    if (fval < 0.0f) {
        uart_putchar('-');
        fval = -fval;
    }

    unsigned long long int_part = (unsigned long long) fval;
    uart_put_unsigned_decimal_raw(int_part);

    if (precision == 0)
        return;

    uart_putchar('.');
    /* Scale the exact binary64 fraction before discarding its low bits.
     * A 53-bit significand times 10^9 is less than 2^83. */
    union {
        double value;
        uint64_t bits;
    } binary = {.value = fval};
    int fraction_bits = 1075 - (int) ((binary.bits >> 52) & 0x7ffU);
    unsigned scale = 1;
    for (int i = 0; i < precision; ++i)
        scale *= 10;

    unsigned digits = 0;
    if (fraction_bits > 0 && fraction_bits < 83) {
        uint64_t significand = (UINT64_C(1) << 52) | (binary.bits & ((UINT64_C(1) << 52) - 1));
        if (fraction_bits < 53)
            significand &= (UINT64_C(1) << fraction_bits) - 1;
        digits = (unsigned) (((__uint128_t) significand * scale) >> fraction_bits);
    }
    while (scale > 1) {
        scale /= 10;
        uart_putchar((char) ('0' + digits / scale));
        digits %= scale;
    }
}
#endif

/* ------------------------------------------------------------------------- */
/* printf                                                                    */
/* ------------------------------------------------------------------------- */
void uart_printf(const char *fmt, ...)
{
    va_list args;
    va_start(args, fmt);

    for (const char *p = fmt; *p; ++p) {
        if (*p != '%') {
            uart_putchar(*p);
            continue;
        }

        /* Parse format specifier flags and width. Width is capped to keep a
         * malformed embedded format string from producing unbounded output. */
        int zero_pad = 0, width = 0;
        int precision = -1;

        if (*++p == '0') {
            zero_pad = 1;
            ++p;
        }

        /* Parse field width (e.g., %8d, %04x) */
        while (*p >= '0' && *p <= '9') {
            if (width < 255)
                width = width * 10 + (*p - '0');
            if (width > 255)
                width = 255;
            ++p;
        }

        /* Parse optional precision (e.g., %.3f) */
        if (*p == '.') {
            precision = 0;
            ++p;
            while (*p >= '0' && *p <= '9') {
                if (precision < 9)
                    precision = precision * 10 + (*p - '0');
                if (precision > 9)
                    precision = 9;
                ++p;
            }
        }

        /* Parse optional length modifiers ('l' for long, 'll' for long long) */
        int is_long = 0;
        int is_longlong = 0;
        if (*p == 'l') {
            is_long = 1;
            ++p;
            if (*p == 'l') {
                is_longlong = 1;
                is_long = 0;
                ++p;
            }
        }

        if (*p == '\0') {
            uart_putchar('%');
            break;
        }

        switch (*p) {
            case 'c': {
                char ch = (char) va_arg(args, int);
                uart_put_padding(width - 1, ' ');
                uart_putchar(ch);
                break;
            }

            case 's': {
                const char *s = va_arg(args, const char *);
                if (s == NULL)
                    s = "(null)";
                int length = 0;
                while (length < width && s[length] != '\0')
                    length++;
                uart_put_padding(width - length, ' ');
                uart_puts(s);
                break;
            }

            case 'd': {
                if (is_longlong)
                    uart_put_signed_decimal(va_arg(args, long long), width, zero_pad);
                else if (is_long)
                    uart_put_signed_decimal(va_arg(args, long), width, zero_pad);
                else
                    uart_put_signed_decimal(va_arg(args, int), width, zero_pad);
                break;
            }

            case 'u': {
                if (is_longlong)
                    uart_put_unsigned_decimal(va_arg(args, unsigned long long), width, zero_pad);
                else if (is_long)
                    uart_put_unsigned_decimal(va_arg(args, unsigned long), width, zero_pad);
                else
                    uart_put_unsigned_decimal(va_arg(args, unsigned int), width, zero_pad);
                break;
            }

            case 'x': /* %x / %X, with optional l/ll length */
            case 'X': {
                unsigned long long hexval;
                if (is_longlong)
                    hexval = va_arg(args, unsigned long long);
                else if (is_long)
                    hexval = va_arg(args, unsigned long);
                else
                    hexval = va_arg(args, unsigned int);

                int ndigits = uart_hex_digits(hexval);

                if (width < ndigits)
                    width = ndigits;
                int padding = width - ndigits;

                for (int j = 0; j < padding; ++j)
                    uart_putchar(zero_pad ? '0' : ' ');

                uart_put_hex(hexval, ndigits, *p == 'X');
                break;
            }

            case 'f': {
#if UART_PRINTF_ENABLE_FLOAT
                uart_put_float(va_arg(args, double), precision);
#else
                (void) va_arg(args, double);
                uart_putchar('%');
                uart_putchar('f');
#endif
                break;
            }

            case '%': {
                uart_putchar('%');
                break;
            }

            default: {
                /* Unknown format specifier: print it literally */
                uart_putchar('%');
                uart_putchar(*p);
                break;
            }
        }
    }
    va_end(args);
}

/* ------------------------------------------------------------------------- */
/* UART Receive Functions                                                    */
/* ------------------------------------------------------------------------- */

int uart_rx_available(void)
{
    /* Status register bit 0 indicates data available */
    return (UART_RX_STATUS & 1) != 0;
}

char uart_getchar(void)
{
    while (!uart_rx_available())
        ;
    /* Reading the data register consumes the byte from the FIFO */
    return (char) UART_RX_DATA;
}

int uart_getchar_nonblocking(void)
{
    if (!uart_rx_available())
        return -1;
    return (int) UART_RX_DATA;
}

size_t uart_getline(char *buf, size_t maxlen)
{
    size_t pos = 0;

    if (maxlen == 0)
        return 0;

    /* Reserve space for null terminator */
    size_t max_chars = maxlen - 1;

    while (pos < max_chars) {
        char c = uart_getchar();

        if (c == '\n' || c == '\r') {
            uart_putchar('\n'); /* Echo newline */
            break;
        }

        /* Handle backspace (ASCII 8 or 127) */
        if (c == '\b' || c == 127) {
            if (pos > 0) {
                --pos;
                /* Erase character on terminal: backspace, space, backspace */
                uart_putchar('\b');
                uart_putchar(' ');
                uart_putchar('\b');
            }
            continue;
        }

        /* Ignore the remaining control characters (below 0x20) */
        if ((unsigned char) c < 32)
            continue;

        buf[pos++] = c;
        uart_putchar(c);
    }

    buf[pos] = '\0';
    return pos;
}
