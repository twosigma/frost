#!/usr/bin/env python3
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

"""Run a secondary or weekly TestRIG job with its registered Sail base."""

import os
import sys

import ci_config
import test_testrig


def main() -> int:
    """Select the base before TestRIG layers its mode-specific settings."""
    if not os.environ.get(ci_config.PROFILE_ENV_VAR, "").strip():
        raise ValueError("profiled TestRIG requires FROST_CI_PROFILE")
    profile = ci_config.resolve_profile()
    if os.environ.get("FROST_SAIL_CONFIG", profile.sail_config) != profile.sail_config:
        raise ValueError(f"FROST_SAIL_CONFIG disagrees with profile {profile.name!r}")
    # The ordinary runner keeps its own standalone configuration. Restrict
    # selection to this invocation, including when TestRIG fails or exits.
    original = test_testrig.SAIL_CONFIG
    try:
        test_testrig.SAIL_CONFIG = ci_config.sail_config_path(profile)
        return test_testrig.main()
    finally:
        test_testrig.SAIL_CONFIG = original


if __name__ == "__main__":
    sys.exit(main())
