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
 * FIX timestamp and fixed-point price parsers. See fix.h for formats and
 * the timestamp conversion's calendar approximation.
 */

#include "fix.h"
#include <stdbool.h>
#include <stddef.h>

uint64_t parse_timestamp(const char *timestamp_string)
{
    /* Expected format: "YYYYMMDD-HH:MM:SS.mmm", so at least 21 characters. A
     * shorter string would be over-read below. */
    int length = 0;
    const char *ptr = timestamp_string;
    const char *format = "YYYYMMDD-HH:MM:SS.mmm";
    while (length < 21 && *ptr) {
        if (format[length] == '-' || format[length] == ':' || format[length] == '.') {
            if (*ptr != format[length])
                return 0;
        } else if (*ptr < '0' || *ptr > '9') {
            return 0;
        }
        length++;
        ptr++;
    }
    if (length < 21) {
        return 0; /* too short */
    }

    /* Extract date components (YYYYMMDD format) */
    int year = (timestamp_string[0] - '0') * 1000 + (timestamp_string[1] - '0') * 100 +
               (timestamp_string[2] - '0') * 10 + (timestamp_string[3] - '0');
    int month = (timestamp_string[4] - '0') * 10 + (timestamp_string[5] - '0');
    int day = (timestamp_string[6] - '0') * 10 + (timestamp_string[7] - '0');

    timestamp_string += 9;

    /* Extract time components (HH:MM:SS.mmm format) */
    int hour = (timestamp_string[0] - '0') * 10 + (timestamp_string[1] - '0');
    int minute = (timestamp_string[3] - '0') * 10 + (timestamp_string[4] - '0');
    int second = (timestamp_string[6] - '0') * 10 + (timestamp_string[7] - '0');
    int milliseconds = (timestamp_string[9] - '0') * 100 + (timestamp_string[10] - '0') * 10 +
                       (timestamp_string[11] - '0');

    if (year < 1970 || month < 1 || month > 12 || day < 1 || day > 31 || hour > 23 || minute > 59 ||
        second > 59)
        return 0;
    /* Approximate calendar relative to 1970-01-01. Scale only after
     * checking that the complete millisecond count fits in nanoseconds. */
    uint64_t days = (year - 1970) * 365 + (month - 1) * 30 + day - 1;
    uint64_t ms = (((days * 24 + hour) * 60 + minute) * 60 + second) * 1000 + milliseconds;
    return ms <= UINT64_MAX / 1000000 ? ms * 1000000 : 0;
}

/* Parse a decimal price string with an optional leading '-' to fixed point
 * with TARGET_SCALE decimal places. Fraction digits past TARGET_SCALE are
 * truncated. The magnitude is built and negated in uint64_t, so the most
 * negative amount parses exactly and no input overflows signed arithmetic;
 * an amount outside the int64_t range is not detected and wraps modulo 2^64. */
fix_price_t parse_price(const char *price_string)
{
    fix_price_t parsed_price;
    uint64_t whole_number_part = 0;
    uint64_t fractional_part = 0;
    int fractional_digits_count = 0;
    const char *decimal_point_position = NULL;
    bool negative = *price_string == '-';

    if (negative)
        price_string++;
    const char *parse_pointer = price_string;

    while (*parse_pointer) {
        if (*parse_pointer == '.') {
            decimal_point_position = parse_pointer;
            break;
        }
        parse_pointer++;
    }

    if (!decimal_point_position) {
        decimal_point_position = parse_pointer; /* Point to null terminator */
    }

    /* Parse whole number part (digits before decimal point) */
    parse_pointer = price_string;
    while (parse_pointer < decimal_point_position && *parse_pointer >= '0' &&
           *parse_pointer <= '9') {
        whole_number_part = whole_number_part * 10 + (*parse_pointer - '0');
        parse_pointer++;
    }

    /* Parse fractional part if decimal point exists */
    if (*decimal_point_position == '.') {
        parse_pointer = decimal_point_position + 1;
        while (*parse_pointer >= '0' && *parse_pointer <= '9' &&
               fractional_digits_count < TARGET_SCALE) {
            fractional_part = fractional_part * 10 + (*parse_pointer - '0');
            fractional_digits_count++;
            parse_pointer++;
        }
    }

    /* Example: "94.0000" gives whole=94, fractional=0, and 4 fractional digits,
     * for a result of 9400000000 (8 implied decimal places). */

    uint64_t result = whole_number_part;

    for (int i = 0; i < fractional_digits_count; i++) {
        result *= 10;
    }

    result += fractional_part;

    /* Scale up to TARGET_SCALE when fewer fractional digits were present */
    for (int i = fractional_digits_count; i < TARGET_SCALE; i++) {
        result *= 10;
    }

    /* GCC converts an out-of-range value to int64_t modulo 2^64. */
    parsed_price.amount = (int64_t) (negative ? 0U - result : result);
    parsed_price.scale = TARGET_SCALE;

    return parsed_price;
}
