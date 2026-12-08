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

/* Additional methods; the original entry points retain their numerical contracts. */
#ifndef DOT_VARIANTS_H
#define DOT_VARIANTS_H
#include <stddef.h>
#include <stdint.h>
int64_t dot_i8_m2(const int8_t *, const int8_t *, size_t);
int64_t dot_u8_m2(const uint8_t *, const uint8_t *, size_t);
int64_t dot_su8_m2(const int8_t *, const uint8_t *, size_t);
int64_t dot_i16_m2(const int16_t *, const int16_t *, size_t);
int64_t dot_i32_m2(const int32_t *, const int32_t *, size_t);
int64_t dot_i32_wacc2_m2(const int32_t *, const int32_t *, size_t);
int64_t dot_i8_m4(const int8_t *, const int8_t *, size_t);
int64_t dot_u8_m4(const uint8_t *, const uint8_t *, size_t);
int64_t dot_su8_m4(const int8_t *, const uint8_t *, size_t);
int64_t dot_i16_m4(const int16_t *, const int16_t *, size_t);
int64_t dot_i32_m4(const int32_t *, const int32_t *, size_t);
int64_t dot_i32_wacc2_m4(const int32_t *, const int32_t *, size_t);
int64_t dot_i8_acc2_m2(const int8_t *, const int8_t *, size_t);
int64_t dot_i16_acc2_m2(const int16_t *, const int16_t *, size_t);
int64_t dot_i32_acc2_m2(const int32_t *, const int32_t *, size_t);
int64_t dot_i64_acc2_m2(const int64_t *, const int64_t *, size_t);
float dot_f32_ord_m2(const float *, const float *, size_t);
float dot_f32_acc2_m2(const float *, const float *, size_t);
double dot_f64_ord_m2(const double *, const double *, size_t);
double dot_f64_acc2_m2(const double *, const double *, size_t);
unsigned long dot_f16_acc2_m2(const uint16_t *, const uint16_t *, size_t);
int64_t dot_i8_acc2_m4(const int8_t *, const int8_t *, size_t);
int64_t dot_i16_acc2_m4(const int16_t *, const int16_t *, size_t);
int64_t dot_i32_acc2_m4(const int32_t *, const int32_t *, size_t);
int64_t dot_i64_acc2_m4(const int64_t *, const int64_t *, size_t);
float dot_f32_ord_m4(const float *, const float *, size_t);
float dot_f32_acc2_m4(const float *, const float *, size_t);
double dot_f64_ord_m4(const double *, const double *, size_t);
double dot_f64_acc2_m4(const double *, const double *, size_t);
unsigned long dot_f16_acc2_m4(const uint16_t *, const uint16_t *, size_t);
int64_t dot_i8_acc2_m8(const int8_t *, const int8_t *, size_t);
int64_t dot_i16_acc2_m8(const int16_t *, const int16_t *, size_t);
int64_t dot_i32_acc2_m8(const int32_t *, const int32_t *, size_t);
int64_t dot_i64_acc2_m8(const int64_t *, const int64_t *, size_t);
float dot_f32_ord_m8(const float *, const float *, size_t);
float dot_f32_acc2_m8(const float *, const float *, size_t);
double dot_f64_ord_m8(const double *, const double *, size_t);
double dot_f64_acc2_m8(const double *, const double *, size_t);
unsigned long dot_f16_acc2_m8(const uint16_t *, const uint16_t *, size_t);
float dot_f16_wacc2_m2(const uint16_t *, const uint16_t *, size_t);
float dot_f16_convert_m2(const uint16_t *, const uint16_t *, size_t);
float dot_f16_wacc2_m4(const uint16_t *, const uint16_t *, size_t);
float dot_f16_convert_m4(const uint16_t *, const uint16_t *, size_t);
#endif
