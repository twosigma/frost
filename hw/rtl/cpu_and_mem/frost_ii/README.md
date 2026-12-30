# FROST-II

FROST-II is the plan for a next-generation, higher-performance core. It is
separate from the original FROST, the two-wide core in
[`../cpu`](../cpu/README.md). The original stays the default core and keeps its
own [roadmap](../../../../ROADMAP.md).

**Status: planning only.** This directory holds no RTL. Work on FROST-II starts
after the original core meets its target clock on the X3 and its open work is
settled.

## Place in the repository

- A build option will select the core. A build that names none gets the
  original FROST.
- FROST-II will use the same [`cpu_top`](../../cpu_top/README.md) ports as the
  original, so the SoC, boards, software and system tests can serve both.
- Both cores will use one copy of each shared module. A change made for
  FROST-II may touch a shared module only if the original core's hardware stays
  the same.
- SystemVerilog names use the prefix `frost_ii`.

[ROADMAP.md](ROADMAP.md) lists the intended features and the order of work.
