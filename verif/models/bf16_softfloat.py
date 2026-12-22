#    Copyright 2026 Two Sigma Open Source, LLC
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""SoftFloat cross-checks for the pinned RISC-V specialization, one worker per process."""

import ctypes

from .bf16_ref import NARROW, SN, SW, VF, VV, WIDEN

_lib = ctypes.CDLL("/usr/local/lib/libsoftfloat.so")
_mode = ctypes.c_uint8.in_dll(_lib, "softfloat_roundingMode")
_flags = ctypes.c_uint8.in_dll(_lib, "softfloat_exceptionFlags")
_tininess = ctypes.c_uint8.in_dll(_lib, "softfloat_detectTininess")
_widen = _lib.bf16_to_f32
_widen.argtypes = [ctypes.c_uint16]
_widen.restype = ctypes.c_uint32
_narrow = _lib.f32_to_bf16
_narrow.argtypes = [ctypes.c_uint32]
_narrow.restype = ctypes.c_uint16
_fma = _lib.f32_mulAdd
_fma.argtypes = [ctypes.c_uint32] * 3
_fma.restype = ctypes.c_uint32


def softfloat(op: str, x: int, y: int, z: int, rm: int) -> tuple[int, int]:
    """Compare both MAC call sequences before returning the raw data and flags."""
    _mode.value = rm
    _tininess.value = 1
    _flags.value = 0
    if op in (WIDEN, SW):
        value = _widen(x)
    elif op in (NARROW, SN):
        value = _narrow(x)
    else:
        assert op in (VV, VF)
        raw = _fma(x << 16, y << 16, z), _flags.value
        _flags.value = 0
        value = _fma(_widen(x), _widen(y), z)
        assert (value, _flags.value) == raw, (x, y, z, rm, raw, value, _flags.value)
    return value, _flags.value
