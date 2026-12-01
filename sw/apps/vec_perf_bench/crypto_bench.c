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
#define VT_TRAP_EXTERN


/* Reuse vec_crypto's known-answer-tested scalar and vector implementations. */
#define main vec_crypto_correctness_main
#include "../vec_crypto/main.c"
#undef main
#include "bench.h"

static uint8_t perf_key[32], perf_input[64], perf_rk[240], perf_out[256];
static aes_key_t perf_aes_key;
static uint8_t perf_iv[12];
static uint32_t perf_state[8];

static void expand128_s(void)
{
    aes_expand_ref(perf_key, 4, perf_out);
}
static void expand128_v(void)
{
    aes128_expand_rvv(perf_key, (uint8_t (*)[16]) perf_out);
}
static void expand256_s(void)
{
    aes_expand_ref(perf_key, 8, perf_out);
}
static void expand256_v(void)
{
    aes256_expand_rvv(perf_key, (uint8_t (*)[16]) perf_out);
}
static void encrypt128_s(void)
{
    aes_encrypt_ref(perf_rk, 10, perf_input, perf_out);
}
static void encrypt128_v(void)
{
    aes_encrypt_rvv(perf_rk, 10, perf_input, perf_out);
}
static void encrypt256_s(void)
{
    aes_encrypt_ref(perf_rk, 14, perf_input, perf_out);
}
static void encrypt256_v(void)
{
    aes_encrypt_rvv(perf_rk, 14, perf_input, perf_out);
}
static void ghash_s(void)
{
    memset(perf_out, 0, 16);
    ghash_ref(perf_out, perf_key, perf_input, 4);
}
static void ghash_v(void)
{
    memset(perf_out, 0, 16);
    ghash_vec(perf_out, perf_key, perf_input, 4);
}
static void sha_s(void)
{
    memcpy(perf_state, H256, 32);
    sha256_block_ref(perf_state, perf_input);
}
static void sha_v(void)
{
    memcpy(perf_state, H256, 32);
    sha256_block_rvv(perf_state, perf_input, K256);
}
static void gcm_s(void)
{
    gcm_encrypt(
        enc_ref, ghash_ref, &perf_aes_key, perf_iv, 0, 0, perf_input, 64, perf_out, perf_out + 64);
}
static void gcm_v(void)
{
    gcm_encrypt(
        enc_vec, ghash_vec, &perf_aes_key, perf_iv, 0, 0, perf_input, 64, perf_out, perf_out + 64);
}

/* Constant AES substitution table avoids untimed exhaustive inversion.
 * The existing independent encryption known answers validate its use. */
static void perf_init_sbox(void)
{
    static const uint8_t table[256] = {
        0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab,
        0x76, 0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4,
        0x72, 0xc0, 0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71,
        0xd8, 0x31, 0x15, 0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2,
        0xeb, 0x27, 0xb2, 0x75, 0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6,
        0xb3, 0x29, 0xe3, 0x2f, 0x84, 0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb,
        0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf, 0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45,
        0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8, 0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5,
        0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2, 0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44,
        0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73, 0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a,
        0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb, 0xe0, 0x32, 0x3a, 0x0a, 0x49,
        0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79, 0xe7, 0xc8, 0x37, 0x6d,
        0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08, 0xba, 0x78, 0x25,
        0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a, 0x70, 0x3e,
        0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e, 0xe1,
        0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
        0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb,
        0x16,
    };
    for (unsigned i = 0; i < 256; i++) {
        sbox[i] = table[i];
        inv_sbox[table[i]] = (uint8_t) i;
    }
}

unsigned bench_crypto(void)
{
    perf_init_sbox();
    /* Retain independent known answers before measuring the random block. */
    test_aes_kat();
    test_gcm_kat();
    for (unsigned i = 0; i < 32; i++)
        perf_key[i] = (uint8_t) (i * 13 + 7);
    for (unsigned i = 0; i < 64; i++)
        perf_input[i] = (uint8_t) (i * 7 + 9);
    bench_pair("aes128_expand", expand128_s, expand128_v, perf_out, 176, 0);
    bench_pair("aes256_expand", expand256_s, expand256_v, perf_out, 240, 0);
    aes_expand_ref(perf_key, 4, perf_rk);
    bench_pair("aes128_encrypt_16", encrypt128_s, encrypt128_v, perf_out, 16, 0);
    aes_expand_ref(perf_key, 8, perf_rk);
    bench_pair("aes256_encrypt_16", encrypt256_s, encrypt256_v, perf_out, 16, 0);
    bench_pair("ghash_64", ghash_s, ghash_v, perf_out, 16, 0);
    bench_pair("sha256_block_64", sha_s, sha_v, perf_state, 32, 0);
    perf_aes_key.rounds = 10;
    aes_expand_ref(perf_key, 4, perf_aes_key.rk);
    bench_pair("aes128_gcm_64", gcm_s, gcm_v, perf_out, 80, 0);
    return vt_failures;
}
