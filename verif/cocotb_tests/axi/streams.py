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

"""Reproducible AXI stimulus, peer timing and accepted-transfer fingerprints."""

import hashlib
import logging
import os
import random
from typing import Any

_LOG = logging.getLogger("cocotb.axi")


class Streams:
    """Keep the fixed regression's shared RNG until a sweep seed is requested."""

    def __init__(self, case: str, fixed: int | str) -> None:
        """Use stable case names to separate streams even in parallel workers."""
        self.case = case
        self.fixed = random.Random(fixed)
        self.seed = (
            os.environ.get("COCOTB_RANDOM_SEED", "").strip()
            or os.environ.get("FROST_DDR_MODEL_SEED", "").strip()
        )
        _LOG.info("AXI case=%s fixed=%s sweep=%s", case, fixed, self.seed or "off")
        self._streams: dict[str, random.Random] = {}

    def rng(self, name: str) -> random.Random:
        """Give a component its own persistent stream during seeded runs."""
        if not self.seed:
            return self.fixed
        if name not in self._streams:
            key = f"{self.seed}/{self.case}/{name}".encode()
            seed = int.from_bytes(hashlib.sha256(key).digest()[:8], "big")
            _LOG.info("AXI stream=%s/%s seed=%d", self.case, name, seed)
            self._streams[name] = random.Random(seed)
        return self._streams[name]


class Trace:
    """Hash ordered requests separately from edge-dependent handshakes."""

    def __init__(self, name: str) -> None:
        """Start an empty trace for a component or port."""
        self.name = name
        self._stimulus = hashlib.sha256()
        self._transfers = hashlib.sha256()

    def request(self, *values: Any) -> None:
        """Record primitive values at generation, before any backpressure."""
        self._stimulus.update(f"{values!r}\n".encode())

    def transfer(self, *values: Any) -> None:
        """Record the cycle, channel and payload of one handshake."""
        self._transfers.update(f"{values!r}\n".encode())

    def report(self) -> tuple[str, str]:
        """Return and log the two replay digests."""
        digests = self._stimulus.hexdigest(), self._transfers.hexdigest()
        _LOG.info("AXI digest %s requests=%s transfers=%s", self.name, *digests)
        return digests
