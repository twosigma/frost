# Two-hart coherence protocol model

`home_model.cpp` is an explicit-state model of the coherence protocol for two
harts that share one L2 home. It visits every reachable state of small
configurations breadth first, checks eleven invariants and prints a
counterexample when one fails. A counterexample to a safety invariant, or a
deadlock, is a shortest run. A starvation counterexample reaches its repeating
cycle by a shortest path, but the cycle comes from a greedy search, so the whole
run need not be shortest. The results hold for the configurations and the
assumptions that this file lists. The model needs only g++. `replay.py` checks a
log of packets from a simulation against the same model.

The RTL in [`hw/rtl/lib/cache`](../../../hw/rtl/lib/cache/README.md) serves one
hart. The model states the rules that a home for two harts has to keep, so that
they can be checked before the RTL is written. The cache README explains the
channels D, P, R, W, WA, G, C and U, and the terms Put, probe, recall and engine.

## Running the model

From the repository root:

```bash
./scripts/frost.py run make -C verif/smp/model small     # the configurations of the fast tests
./scripts/frost.py run make -C verif/smp/model mutants   # reverse one rule at a time
./scripts/frost.py run make -C verif/smp/model full      # every row of the table below
./scripts/frost.py run python3 verif/smp/model/replay.py --self-test
```

`make` builds `sim_build/home_model`, and `make clean` removes it. `THREADS` sets
the number of threads (default 4). The results do not depend on it.

The program can also run one case:

```bash
sim_build/home_model --config c3 --stages 1 --threads 4
sim_build/home_model --config c5 --reverse no-borrow --dump
```

`--stages` can be repeated. `--dump` prints the state after each step,
`--coverage` counts the transitions of each kind. The counts sum to the
transition total for each configuration. `--only N` checks one invariant
alone and `--no-progress` leaves out the search for starvation. With `--limit N`,
the program checks the state count after each batch and stops when it exceeds
N. The program exits with 0 if the invariants hold, 1 if one fails,
2 for a wrong command and 3 at the limit. Without arguments it lists the
configurations and rules.

[`tests/test_smp_model.py`](../../../tests/test_smp_model.py) runs `small`,
`mutants` and the self-test of `replay.py` in the fast suite. It compares their
results with the tables in this file.

## State

- Each hart has the state (I, S or M) of every 32-byte sector, two Put slots, one
  probe in service, up to two committed stores, a prepared local read, the sectors
  that its load queue has sampled, and an LR/SC loop.
- The home has the L2 tags and data, one request per endpoint with its recall
  (probes sent, replies seen, Puts named, absorbed, applied and unacknowledged,
  per hart), fills, engines, four write-back slots and four Put inboxes, one for
  each Put slot of each hart.
- Each link has S register stages. The links of W, WA, G and U hold up to S packets
  per hart, and a hart has one probe or reply on its links at a time. S = 0 hands a
  packet over directly.
- One DMA client reads and writes. One management client sends cbo.clean and
  cbo.flush. Memory answers a write after any delay.

Every copy of a sector carries one bit: whether it equals the newest version. A
write makes every other copy old. No rule orders two old versions, so the bit
loses nothing that the invariants can observe.

Agents take one atomic step at a time, in any order. A packet stays on its link for
any time. R and W keep their order, and P does not pass a WA that left before it.
D, G, C and U can pass every other packet, which allows more orders than the links do.

## Invariants

1. A sector has one writer or any number of readers.
2. The newest version is always held somewhere, and no grant, load or store uses an
   older one. A DMA read returns a version that was the newest at some time between
   its request and its grant. A cbo completes when memory holds the newest version.
3. Each Put is either absorbed by a probe or applied by the home, never both, and
   gets one WA.
4. An arriving Put finds its inbox free.
5. In each probe round, the harts that are done are among those seen, these among
   those probed, and these among those that need a probe.
6. No grant, eviction or completion happens while a reply, a named Put or a WA is
   owed.
7. Each reserved write-back slot belongs to one recall. A slot that holds data is
   freed only by the response to its own write.
8. An SC succeeds only if no other agent wrote its sector after the LR sampled it.
9. A line that is absent from L2 is not Modified in an L1D.
10. Before an agent writes a sector, an invalidation has reached the load queue of
    every other hart that sampled it.
11. No reachable state is a deadlock. In a run that serves every agent fairly, every
    admitted request, every Put and every committed store finishes, and no LR/SC
    loop fails for ever through false denials.

The request check covers the LR and SC requests that the home has admitted. The
check on LR/SC loops is narrower. It looks for a fairly served cycle in which a
hart's SC never succeeds and at least one SC fails for a false denial: an
invalidation before the LR sampled, or a read probe, ended the reservation, so the
SC fails although no agent wrote after the sample. Only the reversed rules
`lr-sample` and `lr-read-probe` deny a reservation that way, so the check shows what
those two rules prevent. It does not show that an SC succeeds in the end: a peer may
write again and again, and the program chooses when to issue an LR or an SC, with no
fairness.

Invariant 11 assumes an abstract scheduler. A step that shares a link, an arbiter, a
tag decision or an L1D with others is strongly fair: it happens if it is possible
again and again. Strongly fair are the steps of a request from admission to release,
tag decisions (a hit, a miss or a refusal for lack of a write-back slot) and grant
installs, the probes and acknowledgements of the home, the steps of a Put including
its lookup, and store drains. Probe service, prepared reads, memory writes and the
responses of other sets are weakly fair: they happen if they stay possible. A
decision that another owner blocks is not a step.

Strong fairness is an assumption, not a proof about any arbiter. A rotating arbiter
grants a step only when its turn comes, so a step that is possible only between its
turns can starve in hardware although the model excludes that run. The RTL has to
provide the assumed service, and its proofs have to show it.

## Configurations

| Configuration | S | States | Transitions | Depth | Target |
|---|---:|---:|---:|---:|---|
| c1 | 0 | 4,360 | 13,400 | 31 | small |
| c1 | 1 | 18,113 | 65,780 | 54 | small |
| c1 | 2 | 18,113 | 65,780 | 54 | small |
| c2 | 0 | 3,522,918 | 11,576,617 | 60 | small |
| c5 | 0 | 373,703 | 1,631,844 | 56 | small |
| c6 | 0 | 8,257 | 19,480 | 40 | small |
| c6 | 1 | 54,584 | 159,694 | 75 | small |
| c6 | 2 | 55,772 | 163,474 | 75 | small |
| c2 | 1 | 43,885,974 | 189,933,003 | 128 | full |
| c2x | 0 | 13,183,030 | 43,704,275 | 69 | full |
| c3 | 0 | 940,869 | 4,094,712 | 71 | full |
| c3 | 1 | 5,519,445 | 26,927,848 | 124 | full |
| c3 | 2 | 5,649,669 | 27,621,664 | 124 | full |
| c4 | 0 | 20,018,975 | 93,905,730 | 80 | full |
| c4 | 1 | 150,200,185 | 848,618,020 | 147 | full |
| c5 | 1 | 4,064,521 | 21,369,564 | 89 | full |
| c5 | 2 | 4,294,743 | 22,941,332 | 92 | full |
| c5x | 0 | 13,010,837 | 62,712,688 | 60 | full |

All eleven invariants hold in every row. Depth is the largest number of steps that a
state needs from the initial one. With four threads, `small` takes about 12 seconds and
0.5 GB, and `mutants` about 7 seconds. `full` takes about 20 minutes. More than half of
that is c4 with S = 1, which needs 22 GB. No other row needs more than 7 GB.

- c1 is one sector with a buffered store and a prepared local read per hart. Its one
  request per hart never puts two packets of a kind on a link, so S = 2 gives the
  states of S = 1.
- c2 is the two halves of one 64-byte line, with GetMZero, cbo.clean and cbo.flush.
  c2x adds evictions of the line by misses of other lines.
- c3 is two lines that share one way in L2 and in each L1D. Misses of other sets take
  write-back slots too.
- c4 is c3 with DMA, one fill and one engine, so every queue can be full.
- c5 is two buffered stores, to two lines in either order, and two request endpoints
  per hart. c5x adds loads.
- c6 is LR/SC loops on one sector against loads and stores of the peer.

A further configuration, `line`, allows every kind of request to one line. `replay.py`
uses it.

## Reversed rules

Each row reverses one rule and names the invariant that fails first. "20 + 13" is a
run of 20 steps to a cycle of 13 that repeats for ever. A row whose rule ends in
"(only N)" checks invariant N alone.

| Rule | The rule | Configuration | S | Fails | Steps |
|---|---|---|---:|---:|---:|
| overlap-read | A store push cancels a prepared local read of its sector. | c1 | 0 | 2 | 10 |
| put-line-scope | GetMZero and cbo wait for a Put of either half of their line. | c2 | 0 | 11 | 26 |
| put-pair-scope | A Put does not wait for a Put of the other half of its line. | c2 | 0 | 11 | 22 |
| admit-source | The completion table admits the requests of both harts. | c1 | 0 | 11 | 1 |
| credited-put | The home takes a Put at any time into the inbox of its slot. | c1 | 0 | 11 | 16 |
| probe-decides-once | A probe that meets a Put absorbs or names it at once and never waits. | c1 | 0 | 11 | 17 |
| put-receipt | A recall remembers each Put that it applied until it ends. | c1 | 0 | 11 | 18 |
| no-borrow | A younger store requests its line only after the older ones are written. | c5 | 0 | 11 | 18 |
| wb-turn | The oldest request refused for lack of a write-back slot gets the next one. | c3 | 0 | 11 | 22 + 3 |
| turn-kept | That request keeps its turn while something else blocks its retry. | c3 | 0 | 11 | 20 + 13 |
| wb-response | A write response frees a slot only if the slot's write was sent. | c3 | 0 | 7 | 13 |
| probe-every-hart | The home probes the peer for a hit and for a miss. | c1 | 0 | 2 | 12 |
| probe-peer | The home probes the peer for a hit. | c1 | 0 | 2 | 12 |
| replay-miss | The home decides a filled request again, which probes the peer. | c3 | 0 | 1 | 28 |
| fill-hold | A filled line keeps its way until its request is decided again. | c3 | 0 | 11 | 12 + 27 |
| lr-sample | An invalidation before an LR samples its data does not fail the SC. | c6 | 0 | 11 | 14 + 18 |
| lr-cut | An invalidation after the sample ends the reservation. | c6 | 0 | 8 | 29 |
| lr-read-probe | A read probe leaves the reservation valid. | c6 | 0 | 11 | 15 + 11 |
| cut-on-miss | An invalidation reaches the load queue even if the L1D misses. | c1 | 0 | 10 | 17 |
| every-reply | A recall with data waits for its last reply. | c1 | 0 | 6 | 17 |
| every-reply (only 5) | As above. | c1 | 0 | 5 | 18 |
| victim-every-hart | An L2 eviction recalls its line from both harts. | c3 | 0 | 9 | 16 |
| slot-until-ack | An L1D reuses a Put slot only after its WA. | c1 | 0 | 2 | 17 |
| slot-until-ack (only 4) | As above. | c3 | 0 | 4 | 30 |
| link-wins | A probe does not absorb a Put that is on the link. | c1 | 1 | 3 | 23 |
| ack-before-probe | P does not pass a WA that the home sent before it. | c1 | 1 | 11 | 29 |
| probe-owns-l1d | The L1D does no local work between a probe's capture and its reply. | c4 | 0 | 3 | 19 |
| slot-fence | A Put slot is not reused while a reply that names it is on its way. | c1 | 1 | none | none |

No invariant fails without `slot-fence` in c1, c3, c5 and c6 with S = 1 and 2, or in
c2 with S = 1. With S = 0 these five have the same states without it. These are
bounded runs whose links keep R before W and do not let P pass an earlier WA; c4,
c2x and c5x did not run with links and without the fence. The result does not allow
an implementation to drop the fence. That is conditional on proofs that the L1D
sends no new W for a slot before its link has accepted the reply that names the slot
(source acceptance), that the home takes the R and the W of a hart in the order of
their sending (receiver processing), that a WA, and a reply that names a slot, are
matched to the Put that they mean (acknowledgement identity), and that R with W, and
P with WA, keep their order across the channels.

For example, `--config c1 --reverse overlap-read` prints:

```text
c1 S=0: 244 states, 603 transitions, depth 9
c1 S=0: invariant 2 fails (the newest version is held and is the one granted), 10 steps
  1. hart 1: a load of X misses and requests GetS
  2. home: the request of hart 1 hits and starts its recall
  3. home: sends ProbeRead to hart 0 for hart 1
  4. hart 0: captures ProbeRead of X
  5. hart 0: answers for X with no data
  6. home: grants the request of hart 1
  7. hart 1: installs its grant and completes
  8. hart 1: prepares a local read of X
  9. hart 1: pushes a store to X
  10. hart 1: the prepared read returns its data
  => a read returns data older than its own hart's store
```

## Packet logs

`replay.py LOG` reads one JSON object per line. Each is a packet that the home sent
or took in a cycle, or a transfer with memory:

```json
{"cycle": 10, "packet": "W", "hart": 0, "addr": "0x80000040", "slot": 0}
{"cycle": 11, "packet": "R", "hart": 0, "addr": "0x80000040", "answer": "wait_put", "slot": 0}
```

| Packet | Fields | Meaning |
|---|---|---|
| D | agent, op, addr | the home admits a request |
| P | hart, addr, op, for | the home sends a probe for hart 0 or 1, "dma" or "fill" |
| R | hart, addr, answer | the home takes a reply |
| W | hart, addr, slot | the home takes a Put |
| WA | hart, addr, slot, kind | the home acknowledges a Put as "applied" or "absorbed" |
| G | agent, addr, op | the home grants a request |
| C | agent, addr | the home takes the completion |
| U | agent, addr | the home releases the request |
| FILL | addr | the line is installed in L2, from memory or as zeros |
| WRITE | addr | the home sends the write of an evicted or cleaned line |
| B | addr | memory answers that write |
| END | none | nothing is outstanding |

An agent is hart 0 or 1, "dma" or "cbo". The opcodes are the names in
`coherence_pkg.sv`. A probe that an L2 eviction or a cbo sends is "for" a "fill". An
answer is "none", "data", "absorbed", "wait_put", "sc_valid" or "sc_invalid"; the third
and fourth also have the field slot. Addresses are numbers or strings such as
`"0x80000040"`. They are aligned to 32 bytes, or to 64 for FILL, WRITE and B and for
the requests and grants of GetMZero and cbo.

Cycles never decrease, and the packets of one cycle can be listed in any order: a log
is accepted only if each cycle has an order that works. Each 64-byte line is replayed
on its own, with at most twelve of its packets in a cycle, counting END but not the C
and U of DMA and cbo, or a G of a cbo that is taken last (below). The replay keeps
every model state that the log allows, because the home does not see what happens
inside an L1D. When no state allows a cycle, the refusal points to the line's first
packet in the original cycle and lists the group that the model rejected:

```text
refused: line 11: 64-byte line 0x80000040, cycle 11: the model does not allow R 0 0 none
```

`replay.py` makes further checks itself, and such a refusal names the packet at
fault. A Put slot serves one sector from its W, or from the reply that absorbed it,
to its WA, whatever the line. A DMA or cbo request has one address in D, G, C and U,
and the model has one of each per line at a time, so a log with more is refused.
Where lines share Put slots in one cycle, the replay takes whole lines one after
another: the line that holds a slot before the cycle first, and the line that holds
it afterwards last. A cycle for which that is impossible, as when two lines exchange
their slots, is refused.

The model releases a cbo at its G, but in the home the later requests of the line
wait for its U. Between the two, `replay.py` refuses a log in which the home serves a
hart or DMA request of the line with a probe, a grant or a fill. A request can be
admitted then. In a cycle that serves the line and has the G but not the U, the model
takes the G after the other packets, and a refusal of that cycle says so. The replay
does not check that the line stays in L2 until that U. A DMA request releases its
sector at its G, so a hart can be served between its G and U, and the replay checks
its C and U for order and address only.

The order that a link keeps between packets of two lines is not checked. A log in
which a hart sends a Put of a second line in a slot before the home has taken the
`wait_put` reply that names the slot is accepted.

`--make-log CONFIG` prints the log of a pseudo-random run. The self-test replays an
example and checks that each forgery is refused at the forged packet. In a longer
run it checks each duplicate before END and each omission before END except FILL.

## Bounds

- The configurations have at most two sectors. The two lines of c3 and c4 share one
  way, and the recall of a line's other half is left out there.
- The two Put slots of a hart are alike, and so are the four write-back slots. States
  that differ only in their order count once.
- Prefetches, AMOs, cbo.inval, instruction fetches, page walks, epochs, resets and
  error responses are left out. An AMO takes the path of a store. Fetches and walks
  read as DMA does.
- Array reads are part of the tag decision, and array updates are part of the grant.
  The home takes C and sends U in one step, except in a replay. A victim leaves L2 in
  the step that ends its recall.
- A hart that holds a sector is assumed to have a load that sampled it, and an
  LR/SC loop that has started has no other access between its LR and its SC.
- A grant that replaces a dirty line waits for a free Put slot.
- `fill-hold` is an assumption about replacement: the model shows that progress
  depends on it with one way, and does not show how an L2 provides it.
- A request of another set waits while a request of the model has the turn. An older
  one that waits too would delay the turn a finite number of times.
- Strong fairness can hide a starvation that arbiters allow. It excludes, for example,
  a request whose retries always come when no fill or way is free, although one
  becomes free in between, and a Put lookup or a store drain that finds its resource
  busy at each of its turns, although it is free in between. The model does not show
  that the arbiters avoid this. A refusal for lack of a write-back slot is not
  excluded.
