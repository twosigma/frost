# Standalone formal tasks

Run these tasks from `formal/` in the FROST image. Give each search a
separate work directory. This command starts the full write-buffer check.

```sh
YOSYS_MAX_THREADS=1 sby -f -d /tmp/claim standalone/store_wbuf_claim.sby claim_bmc
```

The [task list](../README.md#standalone-harnesses) identifies the searches
outside CI. The [witness table](../diagnostics/README.md#standalone-safety-and-reachability)
pairs safety tasks with covers that use the same inputs.

For `store_wbuf_claim`, CI checks steps 0 through 7 with `claim_bmc_d8`
and `claim_cover_d8`. Both use the full model with 25 assertions and
13 covers. A credit across a gap and a delayed pop with refill are
reachable at step 7. The standalone `claim_bmc` asks whether the same
properties hold through step 23. That question remains open.

For `vec_hold_reuse`, CI pairs `vhold_sq_bmc_d11` with
`vhold_sq_cover_d11` and `vhold_sq_cursor_bmc_d11` with
`vhold_sq_cursor_cover_d11`. Each store path checks all three assertions
through step 10, where `c_late_changed_release` reaches a different page
after reuse. CI also runs the three 16-frame covers. Safety through
step 15 is open for both store paths and the load path.
