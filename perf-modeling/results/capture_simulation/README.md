# Memory capture validation

The capture applications are opt-in. Each named RTL group uses shift 3,
16 KiB L1, 256 KiB L2, 256 MiB DDR and one execution. The service sweep is
38, 80 and 160 cycles with jitter and reordering disabled. A complete sweep
contains 30 executions and 114 measured windows. No existing calibration
parameter changes as a result of this capture.

`default_equivalence.json` records Yosys/slang proofs against the starting
main commit, including source and log identities. Each component retains its
own sequential logic. Every child output is an arbitrary common input; every
child input is a compared output. Memory parameters and initial contents
match, and all memory interfaces are compared. This avoids treating undefined
child modules as unconstrained outputs during a flattened proof.

The proof covers both home configurations, both cluster configurations,
the cache package consumer, the default core, hart and CPU. Newly added event
outputs are zero in the default producers. Expanded event inputs are arbitrary
in the consumer proofs, establishing independence from the added fields.
Child types, parameters and interface geometry match. Only the 19 added event
bits are normalized. The profiling aggregator is absent in both default CPU
elaborations. All proofs use `check -assert`, structural/simple equivalence,
two-step induction and `equiv_status -assert`; no undriven nets are replaced
with undefined values. The 369 archived reference RTL/frontend files were
checked against the starting commit. The unchanged-child source premise is
checked separately. Inverting the home readiness output makes the same proof
fail with exactly one unproven output, as required by the negative control.

The complete elaborations, proof scripts and logs are retained in the local
`.capture/equiv/` evidence directory. Directed simulations separately check
the enabled counter values, writeback occupancy, pause alignment and CSR
selection. The stored residual study replay is unchanged apart from its
model-source identity.

Simulation collection: 2/30 executions, 12/114 windows.
The requested matrix is incomplete. Raw logs, loaded executables,
disassemblies and source snapshots are retained per group and service setting.
Only executions with a final success marker, the exact ordered kernel set,
all 141 counters and complete refresh samples are eligible for collection.
DMA overlap and interrupt duty are additional analysis gates; a functional
success marker alone does not establish them. The periodic interrupt observer
bounds its full cost between adjacent normal retirements, including entry,
register saves/restores and return recovery.
