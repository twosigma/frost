# Memory-order litmus tests and trace checker

This directory holds litmus tests for the RISC-V weak memory model (RVWMO), a
table of allowed and forbidden outcomes for each, and a solver that derives
those outcomes. The checker in [`order_check.py`](../order_check.py) decides
whether a recorded execution of two or more harts obeys RVWMO. It shares no code
with the solver. [`tests/test_smp_order.py`](../../../tests/test_smp_order.py)
runs each against the other.

| File | Contents |
|---|---|
| [`suite.py`](suite.py) | The 167 tests and their outcome tables |
| [`rvwmo.py`](rvwmo.py) | The solver |
| [`program.py`](program.py) | Parser and encoder for the litmus text format |
| [`trace_writer.py`](trace_writer.py) | Writes an execution as the traces that the checker reads |
| [`herd.py`](herd.py) | Exchanges tests and results with herd7 |
| [`cli.py`](cli.py) | Command line |
| [`../order_check.py`](../order_check.py) | The trace checker |

Run the tests and print outcome tables with:

```bash
./scripts/frost.py run pytest tests/test_smp_order.py -q
./scripts/frost.py run env PYTHONPATH=verif python3 -m smp.litmus.cli table MP SB
```

## How the outcomes are derived

The tables in `suite.py` are written by hand, and the fast tests require each
one to equal the solver's result. The solver explores global memory orders
that satisfy preserved program order (rules 1 to 13) and satisfies the load
value and atomicity axioms of the [RVWMO
chapter](https://docs.riscv.org/reference/isa/v20260120/unpriv/rvwmo.html), for
every choice of branch directions and SC results. It merges equivalent search
states. An outcome is allowed if one of those orders reaches it. Every other combination of the listed values is
forbidden. An SC that fails performs no memory operation, so no rule involves
it, as in the manual's [formal
models](https://docs.riscv.org/reference/isa/v20260120/unpriv/mm-formal.html).
No result here comes from herd7, which is not in the project image; [the last
section](#compare-with-herd7) describes how to compare with it.

The RVWMO chapter covers scalar loads and stores, AMOs, LR/SC and `fence`. The
suite adds the following operations, in the spelling that `program.py` lists.

| Operation | Treatment |
|---|---|
| Vector load or store | One operation for each element |
| `cbo.zero` | One store for each 32-byte half of the block |
| `cbo.clean`, `cbo.flush`, `cbo.inval` | Stores to the block in the ordering rules and in `fence`. They also precede later loads of the block ([CMO chapter](https://docs.riscv.org/reference/isa/v20260120/unpriv/cmo.html)) |
| `ncread` | A load from main memory that does not look in the coherent caches |
| `ifetch` | An instruction fetch, which only `fence.i` orders. `fence.i` also orders the loads and stores before it before those after it ([Zifencei chapter](https://docs.riscv.org/reference/isa/v20260120/unpriv/zifencei.html)) |
| `ptw` | The read of a page-table entry by a page walk, which only `sfence.vma` orders |
| A column `D<n>` | A device, which performs its accesses one at a time |

After a `cbo.inval` with no later store, a load may return any value that the
bytes held since the last clean or flush. An LR can reserve a value restored
by an earlier invalidation. A peer store after that coherent version still
prevents a successful SC when it intervenes between the LR and the SC.

## Outcomes

Each outcome lists one character per observed value: a digit, or the name of a
location for its address. The outcome in question is the one that the test's
final condition asks about. This table shows the main shapes. The command
`python3 -m smp.litmus.cli table` prints all 167 tests, among them every `fence`
kind in MP, SB and LB, both widths of AMO and LR/SC, and the ISA manual's own
litmus tests.

| Test | Observed values | Outcome in question | RVWMO | Allowed | Forbidden |
|---|---|---|---|---|---|
| `MP` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+fence.w.w+po` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+po+fence.r.r` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+fence.w.w+fence.r.r` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `MP+fence.w.w+addr` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `MP+fence.w.w+ctrl` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+fence.tsos` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `SB` | `0:x7` `1:x7` | 00 | allowed | 00 01 10 11 | none |
| `SB+fence.w.r+fence.rw.rw` | `0:x7` `1:x7` | 00 | forbidden | 01 10 11 | 00 |
| `SB+fence.tsos` | `0:x7` `1:x7` | 00 | allowed | 00 01 10 11 | none |
| `SB+rfi-fence.r.rs` | `0:x10` `0:x11` `1:x12` `1:x13` | 1010 | allowed | 1010 1011 1110 1111 | 0000 0001 0010 0011 0100 0101 0110 0111 1000 1001 1100 1101 |
| `LB` | `0:x5` `1:x5` | 11 | allowed | 00 01 10 11 | none |
| `LB+data+po` | `0:x5` `1:x5` | 11 | allowed | 00 01 10 11 | none |
| `LB+datas` | `0:x5` `1:x5` | 11 | forbidden | 00 01 10 | 11 |
| `LB+ctrls` | `0:x5` `1:x5` | 11 | forbidden | 00 01 10 | 11 |
| `IRIW` | `1:x5` `1:x7` `3:x5` `3:x7` | 1010 | allowed | 0000 0001 0010 0011 0100 0101 0110 0111 1000 1001 1010 1011 1100 1101 1110 1111 | none |
| `IRIW+fence.r.rs` | `1:x5` `1:x7` `3:x5` `3:x7` | 1010 | forbidden | 0000 0001 0010 0011 0100 0101 0110 0111 1000 1001 1011 1100 1101 1110 1111 | 1010 |
| `WRC` | `1:x5` `2:x5` `2:x7` | 110 | allowed | 000 001 010 011 100 101 110 111 | none |
| `WRC+data+addr` | `1:x5` `2:x5` `2:x7` | 110 | forbidden | 000 001 010 011 100 101 111 | 110 |
| `R` | `y` `1:x7` | 20 | allowed | 10 11 20 21 | none |
| `R+fence.rw.rws` | `y` `1:x7` | 20 | forbidden | 10 11 21 | 20 |
| `S` | `x` `1:x5` | 21 | allowed | 10 11 20 21 | none |
| `S+fence.w.w+data` | `x` `1:x5` | 21 | forbidden | 10 11 20 | 21 |
| `2+2W` | `x` `y` | 22 | allowed | 11 12 21 22 | none |
| `2+2W+fence.w.ws` | `x` `y` | 22 | forbidden | 11 12 21 | 22 |
| `CoRR` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `CoWR` | `0:x7` `x` | 21 | forbidden | 11 12 22 | 21 |
| `CoRW` | `0:x5` `x` | 22 | forbidden | 01 02 21 | 22 |
| `CoRW1` | `0:x5` | 1 | forbidden | 0 | 1 |
| `CoWW` | `x` | 1 | forbidden | 2 | 1 |
| `MP+fence.w.w+ctrl-rfi-addr` | `1:x10` `1:x11` `1:x12` | 110 | allowed | 010 011 110 111 | 000 001 100 101 |
| `MP+fence.w.w+addr-rsw-addr` | `1:x10` `1:x11` `1:x12` `1:x13` | 1000 | allowed | 0000 0001 1000 1001 | none |
| `MP+amoswap.w.rl+amoor.w.aq` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `MP+amoswap.w.aq+amoor.w.aq` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+amoswap.w.rl+amoor.w.rl` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+amoswap.w.aqrl+amoor.w.aqrl` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `SB+amoswap.w.aqs` | `0:x7` `1:x7` | 00 | forbidden | 01 10 11 | 00 |
| `SB+amoswap.w.rls` | `0:x7` `1:x7` | 00 | allowed | 00 01 10 11 | none |
| `SB+amoswap.w.aqrls` | `0:x7` `1:x7` | 00 | forbidden | 01 10 11 | 00 |
| `SB+amoswap.w.rl-amoor.w.aqs` | `0:x7` `1:x7` | 00 | forbidden | 01 10 11 | 00 |
| `AMO+AMO.w` | `0:x5` `1:x5` `x` | 001 | forbidden | 012 102 | 001 002 011 101 111 112 |
| `AMO+W.w` | `0:x5` `x` | 01 | forbidden | 02 23 | 01 03 21 22 |
| `LRSC.w+W` | `0:x5` `0:x7` `x` | 001 | forbidden | 002 012 201 212 | 001 011 202 211 |
| `LRSC.w+RR` | `0:x7` `1:x5` `1:x7` | 010 | forbidden | 000 001 011 100 | 010 101 110 111 |
| `LRSC.w+LRSC.w` | `0:x7` `1:x7` `x` | 001 | forbidden | 002 011 101 110 | 000 001 010 012 100 102 111 112 |
| `MP+sc.w.rl+lr.w.aq` | `0:x7` `1:x5` `1:x7` | 010 | forbidden | 000 001 011 100 101 | 010 110 111 |
| `SC+unpaired` | `0:x7` | 0 | forbidden | 1 | 0 |
| `CBO.ZERO+halves` | `1:x5` `1:x7` | 01 | allowed | 00 01 10 11 | none |
| `MP+cbo.zero-fence.w.w+fence.r.r` | `1:x5` `1:x7` `1:x9` | 101 | forbidden | 000 001 010 011 100 | 101 110 111 |
| `MP+cbo.clean-fence.w.w+ncread` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `MP+cbo.clean-po+ncread` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+cbo.flush-fence.w.w+ncread` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `W+cbo.inval+R` | `0:x7` | 0 | allowed | 0 1 | none |
| `W+cbo.clean-cbo.inval+R` | `0:x7` | 0 | forbidden | 1 | 0 |
| `PTE+fence.w.w+sfence.vma` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `PTE+fence.w.w+fence.rw.rw` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `PTE+po+sfence.vma` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `CODE+fence.w.w+fence.i` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |
| `CODE+fence.w.w+fence.rw.rw` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `CODE+po+fence.i` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `MP+vse32-fence.w.w+fence.r.r-vle32` | `1:x5` `1:v2[0]` `1:v2[1]` | 110 | forbidden | 000 001 010 011 111 | 100 101 110 |
| `MP+fence.w.w+addr-vle32` | `1:x5` `1:v2[0]` `1:v2[1]` | 110 | forbidden | 000 001 010 011 111 | 100 101 110 |
| `vse32+fence.r.r` | `1:x5` `1:x7` | 10 | allowed | 00 01 10 11 | none |
| `DMA+fence.r.rs` | `1:x5` `1:x7` `2:x5` `2:x7` | 1011 | forbidden | 0000 0001 0011 0100 0101 0111 1100 1101 1111 | 0010 0110 1000 1001 1010 1011 1110 |
| `DMA+po+fence.r.r` | `1:x5` `1:x7` `2:x5` `2:x7` | 1011 | allowed | 0000 0001 0011 0100 0101 0111 1000 1001 1011 1100 1101 1111 | 0010 0110 1010 1110 |
| `DMA.read+fence.w.w` | `1:x5` `1:x7` | 10 | forbidden | 00 01 11 | 10 |

## Checking a trace

The checker reads one RVFI stream for each hart and one memory event log, with
one JSON object on each line:

```bash
./scripts/frost.py run python3 verif/smp/order_check.py \
    --rvfi hart0.jsonl --rvfi hart1.jsonl --events events.jsonl
```

It exits with 0 for an allowed execution, 1 for a forbidden one and 2 for a
trace that it cannot use, for example because the stream of a hart is missing
or a file is not UTF-8 text. By default the command expects one flush per cached
home line for `cbo.inval`. With `--incomplete`, missing invalidates still count
as flushes. Only `--raw-inval` permits the older values described below. Python
callers checking CPU traces should use `Options(inval_as_flush=True)`. It also exits with 2 if it cannot decide, because
one of the searches described below ends without an answer. `EVENT_FIELDS` in
`order_check.py` lists the events and their fields. An RVFI record needs
`order`, `insn`, `pc_rdata`, `rd_addr`, `rd_wdata`, `mem_addr`, `mem_wmask` and
`mem_wdata`. A numeric field has a JSON integer or a string such as
`"0x80010000"`. Only `trap` and `ok` may also be `true` or `false`.

`mem_addr` is the address of the first byte that a scalar access reads or
writes. `mem_wmask` has a bit for each byte that it writes, and the optional
`mem_rmask` one for each byte that it reads. The checker compares the address
and the write mask with the instruction. If the record of a store has a mask,
all the bytes of the store must be in it. A store or SC must have written the
data of its register, and the address must have the place in its page that the
base register gives. The only exception is a load that crosses a page. Its
record may have just the bytes in the first page, or just those in the second
page and the address where that page starts. The load must then begin at the
place that the base register gives. Bytes that are missing in the read mask of
any other access make no difference. The page itself may be another one, because
address translation changes it: a store of its own base register shows the
virtual address in its data and the physical one in `mem_addr`. Where the stream
has not written such a register yet, its records must agree on what they show of
it. The data of a store gives the bytes that it wrote, and an address gives the
low 12 bits of its base register. If such a load lacks some bytes and its record
starts with a page, the load may have begun there or in the page before. The
checker tries both unless the other records tell which one it is.

The open event of the coherence home gives the bytes of its lines, 32 or 64, in
`line_bytes`. A log with a cache-block operation needs it, or
`--home-line-bytes`, including `cbo.zero`. The checker does not infer it,
because a home with 32-byte lines that lost one of the events of a block would
look like a home with 64-byte lines.

The checker matches each store and cache-block event with the instruction that
made it. An instruction can have made an event of its kind with its bytes and
its data, as far as the stream gives them, and with its reorder-buffer tag where
both have one. An event with the RVFI `order` field can only be that
instruction's. A hart's stores to the same bytes become visible in program
order, so each instruction in turn has the oldest events that it can have made.
A misaligned or vector store and a cache-block operation make several events, of
which some may have `order` and others not. A trapped instruction and a failed
SC generate no store event. An event without an instruction is an error, and so is an
instruction that lacks an event, such as the one for the second half of a
`cbo.zero` or for one home line of a `cbo.clean`. A trapped instruction writes
no register either, whatever its record shows.

The address of an access comes from its record, or if that has no mask, from the
base register. Where the stream has not written that register yet, it still
holds its value from before the trace, which is the same for every access
through it. If the record of another scalar access through it has a mask, the two
are as far apart as their offsets. The record of a vector access does not show
this, because the first element that it accessed may lie elsewhere. Otherwise the
checker looks for a value that explains the events. It accepts the trace if some
values of these registers give an allowed execution, and counts the addresses
that they gave as inferred. A cache-block event gives the block of its
instruction's address but not the place in it, so the checker then tries every
place for another access through the same register. An access for which nothing
shows an address may lie outside the checked range and is not judged. After 4,096
attempts the checker gives up.

The addresses of a hart are translated if the record of a scalar access has
another page than its base register gives, if the addresses of two such accesses
through a register are not as far apart as their offsets, or if the record of a
load has only the bytes in one of its two pages. The base register of an access
without a mask, such as a `cbo.clean`, then gives only its place in a page. The
page is that of the hart's other accesses to the same virtual page, if their
records agree on one, and otherwise any page that explains the events. A
register that the stream has not written has one place in a page for all accesses
through it. If the stream does not show all of this place, the events of these
accesses must fit a common one, and those accesses that then lie in one virtual
page must have one physical page.

With the reorder-buffer tag in `tag` and the retirement time in `t`, each load
is also compared with the cache reads that carry its tag, those requested after
the tag's previous owner retired. One of them must have returned the load's
value, unless the load could have it without them: from an older store of its
hart, or from an earlier read of the same doubleword, which the load queue's
cache may hold. A load with neither such a read nor such a source is rejected.
Where the record does not show the value, as for a floating-point load, any read
or source of its bytes will do. A load to x0 shows no value, so it is held to
this only if its record has a read mask. A squashed instruction with the same
tag may have made some of these reads. The report counts the loads whose reads
it set aside. Every read that names its load with `order` must be that load's
own, also where nothing else shows the load's address: with all its bytes, its
tag and its value. Where the record does not show the tag or the value, the
reads that name the load must agree on it. A vector read that names a load of
other bytes makes the trace unusable.

The RVFI streams give program order, dependencies and load results. The event
log gives the version of a 32-byte sector that each store created, and so the
coherence order. From these the checker finds the store that each load read and
builds preserved program order. The program under test needs no annotation.

| Axiom | Violations |
|---|---|
| Load value | A stale, torn or unknown value in a load, a load that differs from its cache read or has no source, an AMO that returned another value than its event read, a wrong extension of a result, a store with other bytes or data, a store without an instruction, an address that does not fit the base register, a store that crosses a page of translated addresses |
| Coherence | CoRR, CoWR, CoRW, CoWW |
| Atomicity | An AMO that lost a store or wrote a wrong result, a store that became visible in parts, an SC that succeeded after another agent's store or without a reservation, an atomic access to a misaligned address without a trap |
| Progress | A store or cache-block operation that never became visible |
| Global memory order | A cycle, or no order of the operations that an incomplete log lacks |

A violation comes with its witness. For message passing whose fences had no
effect the checker prints:

```
REJECTED
global memory order (cycle): 0:12 store 0x80010000=0x1 --fence w,w--> 0:14 store 0x80010100=0x1 --rf--> 1:11 lw 0x80010100=0x1 --fence r,r--> 1:13 lw 0x80010000=0x0 --fr--> 0:12
```

`0:12` is the instruction with RVFI order 12 on hart 0, and each arrow names the
relation that puts the left operation before the right one. The checker prints a
shortest cycle. It searches from the operations that remain after it has removed,
again and again, those that nothing precedes or nothing follows, which also
leaves those on paths between cycles. If more than 400 remain, it searches from
the first 400 only, so a shorter cycle may exist. If none of those is on a cycle,
it reports one through another operation, so no cycle is missed.

The log also shows facts that software cannot observe. The event of a cache read
names the first and the last version that the read may have seen, `v0` and `v1`.
Its data must match one of these versions or those between them, even where
RVWMO would allow an older value. A hart's own read may also contain its stores
that had been issued and were not visible yet. Stores must become visible in an
order that agrees with the global memory order, so a store that passes a fence
is an error even if no load noticed. Stores with the same time have no order,
because the simulator decides which of them is logged first. An SC must fail
after another hart's store anywhere in the 32-byte sector that its LR read.
`--rvwmo-only` leaves out the checks of the store order and of the reserved
sector. The log still gives the order of the stores to each byte, and a load
still reads what its sector held at one moment, with its own hart's stores over
it.

`--incomplete` accepts a log that ends before every store is visible. A store or
cache-block operation with no event is then ordered after every logged store,
with `--rvwmo-only` too, so the check rejects an execution that needed it
earlier, such as one with a fence between it and a logged store. No load can
have read such a store of another hart, or a value that such a `cbo.inval` of
another hart brought back. All of these operations must also have one order that
keeps preserved program order and in which:

- each AMO read what the log and the operations before it left, and wrote what
  its operation makes of that. With rd x0 the record shows only what it wrote,
  and without a mask not even that, so the checker computes what it can have
  written. Where the stream does not give the operand, any will do;
- what a store or an AMO wrote is one value for all that read it, even where the
  trace does not show it;
- each load after such a store of its own hart read that store, so no other
  hart's store to the same byte comes between the two;
- a `cbo.inval` leaves in each byte of its block any value that the byte held
  since the last `cbo.clean` or `cbo.flush`, for the AMOs after it and for the
  later loads of its own hart;
- no other hart's store to the same byte comes between the store that an LR read
  and the SC.

The search for this order leaves open what an AMO wrote if the trace does not
show it, and so it does with unknown store data and unknown initial values. The
first read of an open byte then shows its value for all others, even if several
stores can have supplied the other bytes of that read. So two loads that
disagree on what one store or AMO wrote are an error, however many values it can
have written. The search gives up after 65,536 states. It may also be
unable to decide a trace in which two AMOs with rd x0 read the same open byte,
the second one because a `cbo.inval` brought it back. In both cases the checker
exits with 2, or with 1 if it finds another error.

A load that retired at or after the log's last event needs no read. The report
counts the stores and cache-block operations with no event.

The verdict has these limits:

- If several versions of a byte hold the value that a load returned, the checker
  uses only the orderings that all of them share. It leaves out the versions
  that the load's cache read, or the hart's accesses to the byte before and
  after the load, rule out. Orderings among several harts can rule out more of
  them. The checker does not work these out, so it accepts a forbidden execution
  if nothing else shows the error. The report counts these loads as ambiguous.
- With `--rvwmo-only` the log does not order an SC against a store that has no
  byte in common with it. If such stores wrote the bytes that its LR read, and
  several of their versions hold what the LR returned, the checker may accept an
  SC that had to fail. Where the log gives the order, the LR has to read the last
  store that another hart made before the SC, or a later one of its own hart.
- The initial value of a byte comes from an `init` event, or else from the first
  read that can have no other source, even after a `cbo.inval`. If that read was
  wrong, only a read that disagrees with it can show the error.
- Ordinary memory-order checks use the cached range, which defaults to
  `0x8000_0000` through `0xffff_ffff`, and ignore the I/O sets of `fence`.
  The checker still verifies explicitly named scalar load samples and atomic
  alignment outside that range.
- With address translation, RVFI records must carry physical addresses. The
  checker does not follow a change of the translation. If the records show only
  one of the physical pages that a virtual page had, it may reject an allowed
  execution because of an access without a mask or a store that crosses a page.
- An access that crosses a page has two physical addresses, of which its record
  gives at most one. The checker reports a scalar store that crosses a page of
  translated addresses as an error, whatever events it has. These are the
  stores whose record has another page than the base register gives, those of
  which another record of the hart shows one page at another physical page,
  and, once any record of the hart shows a translation, those without a mask.
  For any other store it takes the two pages to be adjacent.
- The checker does not judge a load that crosses a page if the read mask of its
  record has only the bytes in one page. If the mask has all of them, or if
  there is no mask and the records show no address translation, it takes the
  two pages to be adjacent.
- Where the stream does not give the data of a store or the operand of an AMO,
  the checker allows any value. It compares the values that two instructions
  take from one register only if the record of a store shows one of them.
- Dependencies through CSRs, floating-point arithmetic and vector registers are
  not followed.
- Masked, strided and indexed vector accesses are checked only against the data
  that the cache returned.
- A vector store that trapped may have written the elements before its fault,
  and the extent of a masked or strided one is not known. It may have made any
  vector write of its hart that names no instruction. Those that no other vector
  store accounts for count as unattributed, and a load of their bytes gives no
  order. In an incomplete log this holds for every later load of the hart, and
  the order of the stores with no event is not checked.
- A page walk or fetch whose event names no instruction counts as part of the
  first instruction that retires after the walk or fetch began. A translation
  that outlives an `sfence.vma` without a second walk is not visible in the log.
- A store write buffer merges and drops stores, so the stores of its core cannot
  be matched to instructions. The checker refuses to check the streams of a core
  whose log has an open event with `store_wbuf`.

## Recording a trace

[`hw/sim/frost_smp_trace.sv`](../../../hw/sim/frost_smp_trace.sv) writes the
event log of a simulation. The module is for simulation only and drives no
signal. The macro `FROST_SMP_TRACE_BIND` binds one instance to each L1D, one to
the coherence home and one to each store write buffer. A write buffer's instance
only marks the log, which tells the checker that it cannot match the stores of
that core. Add these arguments to the Verilator build:

```
-DFROST_SMP_TRACE_BIND hw/sim/frost_smp_trace.sv
```

The simulation then writes the log to the file that `+frost_smp_trace=<path>`
names, and nothing without that argument. `FROST_SMP_TRACE_HART` gives each
L1D's hart number as an expression in the scope of `coherence_l1d`, such as the
name of a parameter. The default is 0. L1Ds in the same log need distinct
hart numbers. The checker names both instances when two open as the same hart.

A store gets its version when it becomes visible: an L1D store when its array
write commits, and a write through the home when the home takes the write's
result from its engine. The home holds the sector until then or longer. A read
gets the first and the last version that it may have seen. The first is the
version when the read was accepted. The last is the version one cycle after its
answer. The home's open event gives the bytes of its lines.

The log has these limits:

- It covers one run from reset. The checker refuses a log in which an instance
  leaves reset twice.
- A load that takes its value from the store queue or the L0 cache makes no L1D
  access and has no event. The checker judges it by its register result, and
  rejects it when neither an older store of its hart nor an earlier read could
  have given it that value.
- Reads and SCs that end in an access fault have no event.
- An agent that writes memory without going through the home is not in the log.
- It ends with the simulation. Stores that wait in a store buffer are then
  missing, so end the program with a `fence` or check the log with
  `--incomplete`.
- The clock period must be at least one time unit, because the log stores
  `$time`.

Collect each hart's RVFI stream separately from the memory event log.
Write one JSON object per instruction record using the RVFI fields above.
If the records carry timestamps, use the event log's time unit.

## Compare with herd7

`export` writes the 130 tests of the base ISA as litmus files, with the solver's
results in the format of a herd7 log. `compare` reads a herd7 log and reports
every outcome that only one side has. With herd7 installed:

```bash
export PYTHONPATH=verif
python3 -m smp.litmus.cli export /tmp/litmus
(cd /tmp/litmus && herd7 -model riscv.cat *.litmus > herd7.log)
python3 -m smp.litmus.cli compare /tmp/litmus/herd7.log
```

`compare` also reads tests from other directories. The
[litmus-tests-riscv](https://github.com/litmus-tests/litmus-tests-riscv)
collection includes a log of herd results for 6,874 tests:

```bash
python3 -m smp.litmus.cli compare litmus-tests-riscv/model-results/herd.logs \
    litmus-tests-riscv/tests
```

The solver agrees on 6,872 of them. The collection has no file for `SB+poscscs`.
For `PPOCA` the log lists `1:x9=0`, which neither of the collection's two
programs of that name can produce, because the hart always stores 1 to that
location before the load.

For this comparison `fence.i` has no effect, as in herd7's model, and
load-acquire and store-release instructions such as `lw.aq` are RCpc. The base
ISA has no such instructions, and the suite does not use them.
