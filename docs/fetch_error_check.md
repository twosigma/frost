# Fetch error ownership on main

Main `88f7255a86d34f8627eab4333acb89406751b7e7` is affected. The
`accepted_cached_branch_abandons_prefetch_error` regression fails in both
line parities for error responses arriving before, during, and after
accepted steering: six failures out of six cases, before applying the fix.
The observed failure is a valid served window with `o_served_fault0=1`
instead of a fresh memory request for the revisited line.

## Effect and trigger

A fetch response must first report an error. The reproducer fills one line
successfully and fails its speculative next-line fetch. Accepted predicted
steering then abandons that candidate window, visits an already cached
line of the same parity, and returns to the failed physical line without
an explicit recovery redirect or invalidation. The direct cache serves the
intervening hit without replacing the parity slot, leaving the abandoned
error record valid. Its physical tag still matches on return, so it
suppresses a fresh request and publishes a stale access fault.

The architectural consequence is a spurious instruction access fault
(cause 1) if that instruction reaches retirement. `fetch_provider` combines
`error_present0` with the served word's fault, the frontend carries that
fault through predecode, and `int_alu_shim` completes `FETCH_FAULT` with
`ExcInstrAccessFault`. The observed provider returns a valid faulted window;
this failure does not hang waiting for memory. A fault-free fetch stream
cannot create this error record. An explicit recovery redirect or
invalidation can clear it, and intervening slot replacement can hide it.

In `fetch_pc_decoupled`, predicted steering uses selection arms 7 and 8,
while `o_fetch_cached_retarget` covers arms 1 through 5. Thus accepted
steering without `i_retarget` is part of the frontend's actual contract.

## Port details

The ownership changes and four formal tasks come from `827bfef12`.
A slot error expires when the loaded physical candidate window no longer
owns its line. A late failed response for an abandoned line drains without
retaining an error. Demanded errors remain available through stalls and
coincident redirects to the same address. Successful cache lines retain
their existing behavior.

Main differs from `717f0feee` in permitting speculative fills and victim
copies during retarget or invalidation. The no-new-fill assertions and
matching regression from `448b896b9` depend on suppression guards absent
from main, so this port retains main's existing fill policy and capture
proofs. The error reproducer enables next-line prefetch together with its
setup redirect, avoiding an unrelated old-target request. It also checks
explicitly for a stale served fault while waiting for the retry. Cache
conflict addresses derive from the configured line count, so the same
checks exercise actual aliases with both 64 and 128 entries. The fill-line
identity declaration precedes its new ownership comparisons to satisfy
strict elaboration; its width, reset behavior, and updates are unchanged.

## Validation

All simulation, proof, and Python checks use the `frost` image through
`bugfix_handoff/tools/fr16.sh`. Every cocotb invocation starts with
`cd tests && make clean`. Program comparisons use random seed `12345`
and otherwise identical configurations on unchanged main RTL and the fix.

The focused baseline command is:

```sh
cd tests && make clean && ./test_run_cocotb.py fetch_provider_direct \
  --testcase 'accepted_cached_branch_abandons_prefetch_error.*'
```

Both fixed direct-cache configurations execute those same six cases as
part of the full 21-case bench. The proof commands select
`fetch_error_ownership` (four tasks) and `fetch_shadow_capture` (six tasks)
through `tests/test_run_formal.py --target <target>`.

| Program | Main cycles | Fixed cycles |
| --- | ---: | ---: |
| CoreMark | 303588 | 303588 |
| csr_test, first run | 49898 | 49898 |
| csr_test, reset run | 49652 | 49652 |

All 158 cases passed across these 11 block and integration benches:

| Bench | Cases |
| --- | ---: |
| fetch_provider_direct | 21 |
| fetch_provider_direct128 | 21 |
| fetch_provider | 19 |
| fetch_provider_errors | 2 |
| fetch_provider_uncached | 2 |
| low_bram_fetch_presenter | 3 |
| imem_predecode_line | 5 |
| imem_predecode_fast_replica | 1 |
| imem_predecode_capacity | 1 |
| if_stage | 51 |
| pd_stage | 32 |

All four `fetch_error_ownership` tasks and all six existing
`fetch_shadow_capture` tasks passed, including induction and cover tasks
for both provider modes. No fill-suppression properties were added to the
capture target.

Both programs passed with cycle counts identical to main. All pre-commit
hooks passed on all files. The full fast suite passed 4,760 tests and
skipped two; its sole failure was strict elaboration of a fill-line
identity used before its declaration. After correcting that declaration
placement, the strict case passed its targeted rerun across all 1,051 views.
Thus 4,761 fast tests passed in the
full run and resolved recheck, with two skipped and no unresolved failures.
Both direct-provider benches and the provider proofs were also rerun after
the declaration move. Local logs and XML reports are retained in
`.fetcherrcheck/` in this worktree.
