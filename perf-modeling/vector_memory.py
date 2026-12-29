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

"""Timing of the hart line client, coherent home array and vector prefetcher."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

import frost_perf_model as model

HOME_RESULTS = 8
SECTOR_BYTES = 32
VECTOR_FILL_BUDGET = 6
VECTOR_SAMPLE_LIMIT = 8
PREFETCH_INTERVAL = 15
RETURN_WINDOW = 8
DEMAND_QUIET_CYCLES = 8


@dataclass(frozen=True)
class HomeLookup:
    """A demand or tag-only prefetch waiting for a result engine."""

    request: model.Request
    reserve: int | None = None
    complete: model.Completion | None = None


class VectorHome(model.CoherentHome):
    """Schedule tag launches, sector replies and line fills on separate paths."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize the shared cache state and the vector's registered ports."""
        super().__init__(*args, **kwargs)
        clock = self.clock_cycles
        # Three ULTRA tag stages with folded Select, then Reply. The all-way
        # data read launches on the same edge and arrives three edges later
        # than the tag decision (coherence_home_array).
        self.tag_reply = 4 * clock
        self.data_cycles = 3 * clock
        # The VMU payload queue, line ingress FIFO and shared D selection
        # precede dispatch. GetS on the fast D port goes straight to dispatch.
        self.waiter_count = 3
        self.next_tag = 0
        self.next_grant = 0
        self.next_memory = 0
        self.next_probe = 0
        self.last_tag_set = -1
        self.last_tag_claim = -1
        self.next_client_d = 0
        self.last_d_prefetch = False
        self.payloads: deque[tuple[model.Request, int]] = deque()
        self.client_slots: dict[Any, int] = {}
        self.live_client_slots: set[int] = set()
        self.client_demands: deque[model.Request] = deque()
        self.early_responses: dict[int, tuple[model.Completion, bool]] = {}
        self.release_responses: deque[tuple[model.Completion, bool, int]] = deque()
        self.next_work_select = 0
        self.waiting: deque[HomeLookup] = deque()
        self.work_pending = False
        self.tag_reply_at = -1
        self.tag_turn = 0
        self.held_tag: (
            tuple[model.Request, int | None, model.Completion | None] | None
        ) = None
        self.tag_selected_by_arbiter = False
        self.tag_select_pending = False
        self.engine_for: dict[int, int] = {}
        self._dma_line_counts: dict[int, int] = {}
        self.snapshot_armed = False
        self.installing_sets: dict[int, int] = {}
        self.tag_reply_by_set: dict[int, int] = {}
        self.update_offers: deque[tuple[str, Any, int, int]] = deque()
        self.updated_set: tuple[int, int] | None = None
        self.seats_closed_at: dict[int, int] = {}
        self.vector_prefetch: VectorPrefetcher | None = None

    def prefetch_room(self, reserve: int) -> bool:
        """Require both fill headroom and two free write-back slots."""
        return super().prefetch_room(reserve) and (
            self.wb_slots < 2 or self._free_wb_sample() >= 2
        )

    def submit(self, request: model.Request) -> bool:
        """Admit GetS on the fast D port for the serialized load control."""
        self._accept_demand(request)
        return True

    def offer_sector(self, request: model.Request, slot: int) -> None:
        """Queue a sector in the VMU's two-entry payload register."""
        assert len(self.payloads) < 2
        self.payloads.append((request, slot))

    def step_line_client(self) -> None:
        """Move a payload into the line-client FIFO and arbitrate its D and reply."""
        if self.payloads and self.payloads[0][1] not in self.live_client_slots:
            payload, slot = self.payloads.popleft()
            self.live_client_slots.add(slot)
            self.client_slots[payload.request_id] = slot
            self.loop.after(
                2 * self.clock_cycles, lambda: self.client_demands.append(payload)
            )
        if self.loop.cycle >= self.next_client_d and self.client_demands:
            self.next_client_d = self.loop.cycle + 2 * self.clock_cycles
            self.last_d_prefetch = False
            request = self.client_demands.popleft()
            self._accept_demand(request)
            prefetch = self.vector_prefetch
            if prefetch is not None and not request.is_write:
                self.loop.after(
                    self.clock_cycles,
                    lambda: prefetch.observe(request.address // self.line_bytes),
                )
        # coherence_dma_ingress has one response register and favors U over
        # early reads, picking the lowest-numbered waiting read slot on ties.
        if self.loop.cycle % self.clock_cycles == 0:
            if self.release_responses:
                deliver, ok, slot = self.release_responses.popleft()

                def finish_release(
                    d: model.Completion = deliver, o: bool = ok, s: int = slot
                ) -> None:
                    d(o)
                    self.loop.after(
                        self.clock_cycles, lambda: self.live_client_slots.remove(s)
                    )

                self.loop.after(self.clock_cycles, finish_release)
            elif self.early_responses:
                slot = min(self.early_responses)
                deliver, ok = self.early_responses.pop(slot)
                self.loop.after(self.clock_cycles, lambda d=deliver, o=ok: d(o))

    def _accept_demand(self, request: model.Request) -> None:
        self._home_live[request.request_id] = request
        line = request.address // self.line_bytes
        for key, (predicted, nofill) in list(self._prefetch_nofill.items()):
            if (
                predicted == line
                and not nofill
                and key not in self._prefetch_dispatched
            ):
                self._prefetch_nofill[key] = (predicted, True)
        work = HomeLookup(request)
        # Under D_DATA_LATE=1, DMAWrite cannot take direct work dispatch
        # (coherence_home_completions).
        if (
            not request.is_write
            and not self.waiting
            and self.loop.cycle >= self.next_work_select
            and len(self.engine_for) < HOME_RESULTS
        ):
            self._dispatch(work)
        else:
            self.waiting.append(work)
            self._schedule_work()

    def accept_prefetch(
        self, line: int, reserve: int, complete: model.Completion
    ) -> bool:
        """Use the same D arbiter, followed by the prefetch work selector."""
        if self.loop.cycle < self.next_client_d or (
            self.last_d_prefetch and self.client_demands
        ):
            return False
        self.next_client_d = self.loop.cycle + 2 * self.clock_cycles
        self.last_d_prefetch = True
        request = model.Request(
            line * self.line_bytes,
            False,
            "prefetch",
            ("prefetch", line),
            lambda _ok: None,
        )
        self._prefetch_nofill[id(request)] = (
            line,
            any(
                live.address // self.line_bytes == line
                for live in self._home_live.values()
            ),
        )

        def queue() -> None:
            self.waiting.append(HomeLookup(request, reserve, complete))
            self._schedule_work()

        self.loop.after(self.clock_cycles, queue)
        return True

    def _schedule_work(self) -> None:
        if self.waiting and not self.work_pending:
            self.work_pending = True
            self.loop.at(
                max(self.next_work_select, self.loop.cycle + self.clock_cycles),
                self._select_work,
            )

    def _select_work(self) -> None:
        self.work_pending = False
        selected = self.waiting[0]
        # Seating is available only while an admission is waiting in the
        # completion table. The selected engine must make a tag decision.
        self.waiting = deque(
            work for work in self.waiting if not self._park_waiting(work.request)
        )
        if len(self.engine_for) < HOME_RESULTS:
            if self.waiting and self.waiting[0] is selected:
                self._dispatch(self.waiting.popleft())
            else:
                # A concurrent park cancels the registered work selection.
                # The selector gets another turn after that edge.
                self.next_work_select = self.loop.cycle + 2 * self.clock_cycles
        self._schedule_work()

    def _dispatch(self, work: HomeLookup) -> None:
        self.engine_for[id(work.request)] = min(
            set(range(HOME_RESULTS)).difference(self.engine_for.values())
        )
        self.next_work_select = self.loop.cycle + 2 * self.clock_cycles
        self.loop.after(
            self.clock_cycles,
            lambda: self._enqueue(work.request, work.reserve, work.complete),
        )

    def _find(self, set_index: int, tag: int) -> int | None:
        # A pin protects replacement of the row. It leaves the other sector's
        # read available even while this sector holds its completion.
        return next(
            (
                way
                for way, line in enumerate(self._ways(set_index))
                if line.valid and line.tag == tag
            ),
            None,
        )

    def _schedule_home(self) -> None:
        if self.held_tag is not None or self.tag_select_pending or not self.lookups:
            return
        cycle = self.loop.cycle
        if (
            len(self.lookups) == 1
            and cycle > self.tag_reply_at
            and cycle >= self.next_tag
        ):
            self.held_tag = self.lookups.popleft()
            self.tag_selected_by_arbiter = False
            self._lookup()
        else:
            self.tag_select_pending = True
            self.loop.after(self.clock_cycles, self._select_tag)

    def _select_tag(self) -> None:
        self.tag_select_pending = False
        # The arbiter holds a rotating engine selection until the array
        # takes it. A direct launch into Idle leaves the rotation intact.
        choice = min(
            self.lookups,
            key=lambda entry: (
                (self.engine_for[id(entry[0])] - self.tag_turn) % HOME_RESULTS
            ),
        )
        self.lookups.remove(choice)
        self.held_tag = choice
        self.tag_selected_by_arbiter = True
        self.loop.at(self._edge(max(self.loop.cycle, self.next_tag)), self._lookup)

    def _lookup(self) -> None:
        assert self.held_tag is not None
        request, reserve, complete = self.held_tag
        _, index, _ = self._set_and_tag(request.address)
        cycle = self.loop.cycle
        # The array's Reply can accept the next tag, except when it claims
        # the same set. A tag/data update can also delay a lookup to its set.
        update_conflict = self.updated_set == (cycle, index) or (
            bool(self.update_offers)
            and self.update_offers[0][2] == index
            and cycle >= self.update_offers[0][3]
        )
        same_set_claim = cycle == self.last_tag_claim and index == self.last_tag_set
        if same_set_claim or update_conflict:
            self.next_tag = cycle + self.clock_cycles
            self.stats["same_set_bubbles"] += same_set_claim
            self.stats["install_tag_bubbles"] += update_conflict
            self.loop.at(self.next_tag, self._lookup)
            return
        self.held_tag = None
        if self.tag_selected_by_arbiter:
            self.tag_turn = (self.engine_for[id(request)] + 1) % HOME_RESULTS
        self.next_tag = cycle + self.lookup_interval_cycles
        self.tag_reply_at = cycle + self.tag_reply
        self.tag_reply_by_set[index] = self.tag_reply_at
        self.stats["tag_lookups"] += 1
        spec = cycle > self.installing_sets.get(index, -1)
        self.loop.after(
            self.tag_reply,
            lambda: self._decide(request, reserve, complete, spec),
        )
        self._schedule_home()

    def _park_waiting(self, request: model.Request) -> bool:
        line = request.address // self.line_bytes
        fill = self.mshrs.get(line)
        if (
            request.source != "dma"
            or request.is_write
            or fill is None
            or fill.home_ready
            or self.loop.cycle >= self.seats_closed_at.get(line, self.loop.cycle + 1)
            or len(fill.waiters) >= self.waiter_count
        ):
            return False
        fill.waiters.append(request)
        self.stats["parked_before_lookup"] += 1
        return True

    def _decide(
        self,
        request: model.Request,
        reserve: int | None,
        complete: model.Completion | None,
        spec: bool,
    ) -> None:
        line, index, tag = self._set_and_tag(request.address)
        resident = self._find(index, tag) is not None
        if reserve is not None:
            _, nofill = self._prefetch_nofill.pop(id(request))
            self._prefetch_dispatched.remove(id(request))
            fills = len(self.mshrs)
            self.prefetch_lookup(line, self.mshr_count if nofill else reserve)
            claim = resident or len(self.mshrs) > fills
            done = complete
            assert done is not None

            # A tag-only result reaches G through Result and the grant
            # register. The prefetch endpoint holds its identity past G.
            def prefetch_grant(ok: bool) -> None:
                self._release_engine(request)
                done(ok)

            self._grant(prefetch_grant, True, 2 + int(resident))
        else:
            pinned = any(
                state["sector"] == request.address // SECTOR_BYTES
                and identity != request.request_id
                for identity, state in self._dma_service.items()
            )
            active = self.mshrs.get(line)
            # A replay can enter as soon as its own fill is installed.
            installing = (
                active is not None
                and not active.home_ready
                and line in self.seats_closed_at
                and self.loop.cycle >= self.seats_closed_at[line]
            )
            # coherence_home.sv read_waiter excludes DMAWrite: a write that
            # misses an already-active fill cannot seat and retries at tags.
            write_blocked_by_fill = (
                request.is_write
                and active is not None
                and not active.home_ready
                and request not in active.waiters
            )
            accepted = (
                not pinned
                and not installing
                and not write_blocked_by_fill
                and line not in self._wb_lines.values()
                and model.CacheLevel._submit(self, request)
            )
            if not accepted:
                self._release_engine(request)
                self.waiting.append(HomeLookup(request))
                self.stats["lookup_retries"] += 1
                self._schedule_work()
                return
            claim = resident or active is None
            if request.source == "dma" and resident:
                self._start_dma_service(request)
                # DMAWrite sets needs_data=0 (coherence_home_engine): it never
                # reads the data array. Only DMARead needs an extra row turn
                # when a set write blocked its speculative read.
                extra_row_turn = not spec and not request.is_write
                self._dma_service[request.request_id]["array_wait"] = (
                    (2 * self.clock_cycles + self.tag_reply) if extra_row_turn else 0
                )
            else:
                self._release_engine(request)
            if active is not None and active.home_ready and request in active.waiters:
                active.waiters.remove(request)
                if not active.waiters:
                    self.loop.after(self.clock_cycles, lambda: self._free_fill(active))
        if claim:
            self.last_tag_set = index
            self.last_tag_claim = self.loop.cycle
        self._schedule_home()

    def _allocate_miss(
        self,
        request: model.Request,
        line_address: int,
        set_index: int,
        victim_way: int,
        slot: int,
    ) -> model.MissStatus | None:
        status = super()._allocate_miss(
            request, line_address, set_index, victim_way, slot
        )
        # Unlike GetS, DMARead has no fill-forward grant. Even its primary
        # takes a seat and runs the resident probe and tag/data lookup after install.
        if status is not None and request.source == "dma":
            status.waiters.append(request)
        return status

    def _send_fill(self, status: model.MissStatus) -> None:
        if status.fill_started:
            return
        # The memory packet registers once after fill allocation. The
        # bridge then stages the AR and the controller's R back to the home.
        self.loop.after(2 * self.clock_cycles, lambda: self._send_memory(status))

    def _send_memory(self, status: model.MissStatus) -> None:
        if status.fill_started:
            return
        if self.loop.cycle < self.next_memory:
            self.loop.at(self.next_memory, lambda: self._send_memory(status))
            return
        super()._send_fill(status)
        if status.fill_started:
            self.next_memory = self.loop.cycle + 2 * self.clock_cycles
            prefetch = self.vector_prefetch
            if prefetch is not None:
                self.loop.after(
                    self.clock_cycles,
                    lambda: prefetch.read_issued(status.primary.source != "prefetch"),
                )

    def _send_writeback(self, status: model.MissStatus) -> bool:
        """Share the home's registered memory picker with fill reads."""
        if status.wb_sent:
            return True
        if self.loop.cycle < self.next_memory:
            self.loop.at(self.next_memory, lambda: self._begin_miss(status))
            return True
        if super()._send_writeback(status):
            self.next_memory = self.loop.cycle + 2 * self.clock_cycles
            return True
        return False

    def _fill_done(self, status: model.MissStatus, ok: bool) -> None:
        # Three hardware link stages at MEMORY_LINK_STAGES=0: cpu_memory_fabric
        # pending register, cpu_axi_master AR register, and cpu_axi_master R
        # register. (axi_behavioral_memory's legacy +1 countdown is on DDR.)
        self.loop.after(3 * self.clock_cycles, lambda: self._memory_return(status, ok))

    def _memory_return(self, status: model.MissStatus, ok: bool) -> None:
        if self.vector_prefetch is not None:
            self.loop.after(self.clock_cycles, self.vector_prefetch.read_returned)
        self._ready_to_install(status, ok)

    def _ready_to_install(self, status: model.MissStatus, ok: bool) -> None:
        if status.recall_pending or status.recalled:
            status.deferred_fill = ok
            return
        if not ok:
            self._install_and_respond(status, False)
            return
        if status.primary.source == "l1d":
            self._grant(status.primary.complete, ok, 3)
        # FillInstall offers an update through the registered update arbiter.
        self._offer_update("install", status, status.set_index, 2 * self.clock_cycles)

    def _offer_update(
        self, kind: str, payload: Any, set_index: int, delay: int
    ) -> None:
        due = self.loop.cycle + delay
        self.update_offers.append((kind, payload, set_index, due))
        if len(self.update_offers) == 1:
            self.loop.at(due, self._update_turn)

    def _update_turn(self) -> None:
        kind, payload, index, _ = self.update_offers[0]
        cycle = self.loop.cycle
        tag_reply = self.tag_reply_by_set.get(index, -1)
        if cycle <= tag_reply:
            self.loop.at(tag_reply + self.clock_cycles, self._update_turn)
            return
        self.update_offers.popleft()
        self.updated_set = (cycle, index)
        # The set holds speculative data reads off through DATA_WRITE_LATENCY+1.
        write_done = cycle + 3 * self.clock_cycles
        self.installing_sets[index] = max(
            self.installing_sets.get(index, -1), write_done
        )
        if kind == "install":
            status = payload
            # An accepted update closes seating and wakes the saved readers.
            self.seats_closed_at[status.line_address] = cycle
            self.loop.after(self.clock_cycles, lambda: self._wake_waiters(status))
            self.loop.at(write_done, lambda: self._install_and_respond(status, True))
        else:
            done_cb = payload
            self.loop.at(write_done, done_cb)
        if self.update_offers:
            _, _, _, due = self.update_offers[0]
            self.loop.at(max(due, cycle + 2 * self.clock_cycles), self._update_turn)

    def _recall_memory(self, status: model.MissStatus) -> None:
        status.recalled = False
        if status.deferred_fill is not None:
            self._ready_to_install(status, status.deferred_fill)
            status.deferred_fill = None

    def _install_and_respond(self, status: model.MissStatus, ok: bool) -> None:
        self.seats_closed_at.pop(status.line_address, None)
        line = self._ways(status.set_index)[status.way_index]
        line.tag = status.line_address // self.sets_count
        line.valid, line.dirty, line.reserved_by = ok, status.write_intent, None
        line.prefetched = status.primary.source == "prefetch"
        status.home_ready = True
        if not ok:
            for waiter in status.waiters or [status.primary]:
                waiter.complete(False)
            status.waiters.clear()
        if not status.waiters:
            self.loop.after(self.clock_cycles, lambda: self._free_fill(status))

    def _wake_waiters(self, status: model.MissStatus) -> None:
        # The work selector prefers filled seats to requests that have not
        # looked up yet, with rotation within each class.
        self.waiting.extendleft(
            HomeLookup(request) for request in reversed(status.waiters)
        )
        self._schedule_work()

    def _start_dma_service(self, request: model.Request) -> None:
        if request.request_id in self._dma_service:
            return
        assert self.l1d is not None
        address, index, tag = self._set_and_tag(request.address)
        way = self._find(index, tag)
        assert way is not None
        state = dict(
            line=address,
            sector=request.address // SECTOR_BYTES,
            set=index,
            way=way,
            data=request.is_write,
            is_write=request.is_write,
            probe=False,
            finishing=False,
            ok=True,
        )
        self._dma_service[request.request_id] = state
        self._dma_line_counts[address] = self._dma_line_counts.get(address, 0) + 1
        self._ways(index)[way].reserved_by = -1

        def replied(dirty: bool) -> None:
            if dirty:
                raise NotImplementedError("vector feeder requires disjoint L1D buffers")
            state["probe"] = True
            self._finish_dma_service(request)

        self.stats["dma_probes"] += 1
        armed = self.snapshot_armed
        # coherence_l1d.sv updates pf_defer_q only on ProbeSnapshot/ProbeRead;
        # ProbeInvalidate (DMAWrite) leaves the clear-page snapshot mode intact.
        if not request.is_write:
            self.snapshot_armed = True
        self._offer_dma_probe(request, armed, replied)

    def _offer_dma_probe(
        self,
        request: model.Request,
        armed: bool,
        replied: model.Completion,
    ) -> None:
        # P selection and acceptance take two edges from Reply.
        earliest = self.loop.cycle + 2 * self.clock_cycles

        def try_probe() -> None:
            if self.loop.cycle < self.next_probe:
                self.loop.at(self.next_probe, try_probe)
                return
            if request.is_write:
                # ProbeInvalidate with a clean CPU cut replies at P+4 and holds
                # the L1D probe port through P+5 (coherence_l1d, lq_coherence_port).
                assert self.l1d is not None
                _, l1_set, l1_tag = self.l1d._set_and_tag(request.address)
                dirty = any(
                    line.valid and line.tag == l1_tag and line.dirty
                    for line in self.l1d._ways(l1_set)
                )
                self.next_probe = self.loop.cycle + 5 * self.clock_cycles
                self.loop.after(4 * self.clock_cycles, lambda: replied(dirty))
            elif armed:
                # Clear-page L1D page filter returns a clean Snapshot R at P+1
                # with II>=2 (coherence_l1d_page_filter).
                self.next_probe = self.loop.cycle + 2 * self.clock_cycles
                self.loop.after(self.clock_cycles, lambda: replied(False))
            else:
                assert self.l1d is not None
                self.next_probe = self.loop.cycle + 4 * self.clock_cycles
                self.l1d.offer_probe(request.address, replied)

        self.loop.at(earliest, try_probe)

    def release_request(self, identity: Any) -> None:
        """Release the identity at U while preserving any sibling row pin."""
        state = self._dma_service.get(identity)
        super().release_request(identity)
        if identity in self.client_slots:
            slot = self.client_slots.pop(identity)
            if slot in self.early_responses:
                deliver, ok = self.early_responses.pop(slot)
                self.release_responses.append((deliver, ok, slot))
            elif state is None or not state["is_write"]:
                self.loop.after(
                    self.clock_cycles, lambda: self.live_client_slots.remove(slot)
                )
        if state is not None:
            line = state["line"]
            remaining_line = self._dma_line_counts[line] - 1
            if remaining_line:
                self._dma_line_counts[line] = remaining_line
                self._ways(state["set"])[state["way"]].reserved_by = -1
            else:
                del self._dma_line_counts[line]

    def _respond(self, request: model.Request, ok: bool = True) -> None:
        if request.source != "dma":
            # A GetS has no Snapshot, so its early engine result reaches G
            # one edge after the array's data is valid.
            self._grant(request.complete, ok, 1)
            return
        if request.is_write:
            return
        state = self._dma_service[request.request_id]

        def data_ready() -> None:
            state["data"], state["ok"] = True, ok
            self._finish_dma_service(request)

        self.loop.after(state["array_wait"], data_ready)

    def _finish_dma_service(self, request: model.Request) -> None:
        state = self._dma_service[request.request_id]
        if not state["data"] or not state["probe"] or state["finishing"]:
            return
        state["finishing"] = True

        def grant(ok: bool) -> None:
            # The grant capture and ingress response register give reads an
            # early beat on the shared response register before C/U drops their
            # pin. Stores queue their response at U (favoring U over early reads).
            self._release_engine(request)
            release = 5 * self.clock_cycles
            if request.is_write:

                def release_write() -> None:
                    slot = self.client_slots[request.request_id]
                    self.release_request(request.request_id)
                    self.release_responses.append((request.complete, ok, slot))

                self.loop.after(release, release_write)
            else:
                slot = self.client_slots[request.request_id]
                self.loop.after(
                    release, lambda: self.release_request(request.request_id)
                )
                self.loop.after(
                    self.clock_cycles,
                    lambda: self.early_responses.__setitem__(
                        slot, (request.complete, ok)
                    ),
                )

        if request.is_write:
            # DMAWrite enters Update after ProbeInvalidate replies: update
            # select + accept (2), DATA_WRITE_LATENCY+1 (3), Result + G (2).
            self._offer_update(
                "write",
                lambda: self._grant(grant, state["ok"], 2),
                state["set"],
                2 * self.clock_cycles,
            )
        else:
            self._grant(grant, state["ok"], 2)

    def _release_engine(self, request: model.Request) -> None:
        del self.engine_for[id(request)]

    def _grant(self, deliver: model.Completion, ok: bool, stages: int) -> None:
        # An occupied G register spends one edge on the handshake and loads
        # its successor on the following edge (coherence_home_completions).
        earliest = self.loop.cycle + stages * self.clock_cycles

        def try_grant() -> None:
            if self.loop.cycle < self.next_grant:
                self.loop.at(self.next_grant, try_grant)
                return
            self.next_grant = self.loop.cycle + 2 * self.clock_cycles
            deliver(ok)

        self.loop.at(earliest, try_grant)


@dataclass
class VectorStream(model.PrefetchStream):
    """The data table's confirmed successor and cross-page history."""

    track_only: bool = False
    page_history: int = 0
    next_page_ok: bool = False


class VectorPrefetcher:
    """Vector-only view of coherence_prefetch_agent and l2_stream_prefetcher."""

    def __init__(
        self,
        home: VectorHome,
        config: model.ModelConfig,
        *,
        fill_budget: int = VECTOR_FILL_BUDGET,
        interval: int = PREFETCH_INTERVAL,
    ) -> None:
        """Initialize the stream table and the prediction endpoint's credits."""
        self.home = home
        self.config = config
        self.clock = config.l2_clock_cycles
        self.fill_budget = fill_budget
        self.interval = interval
        self.streams: list[VectorStream | None] = [None] * config.l2_prefetch_streams
        self.victim = 0
        self.age = 0
        self.next_load = 0
        self.demand_hold_until = 0
        self.return_until = 0
        self.page_bytes = config.prefetch_page_bytes
        self.page_lines = self.page_bytes // config.l2_line_bytes
        self.ddr_base = config.soc.ddr_base
        self.ddr_limit = config.soc.ddr_base + config.soc.ddr_bytes
        self.reserve = config.l2_mshrs // 4
        self.live: set[int] = set()
        self.pending: set[int] = set()
        self.offer: tuple[int, int] | None = None
        self.training: deque[tuple[int, int, bool]] = deque()

    def read_issued(self, demand: bool) -> None:
        """Reopen training and start the quiet timer for a demand read."""
        self.age = 0
        if demand:
            # Registered demand pulse plus the seven-cycle hold counter.
            self.demand_hold_until = (
                self.home.loop.cycle + DEMAND_QUIET_CYCLES * self.clock
            )

    def read_returned(self) -> None:
        """Open the return window for an overlapping prediction."""
        self.return_until = self.home.loop.cycle + RETURN_WINDOW * self.clock

    def observe(self, line: int) -> None:
        """Sample an accepted cached sector for stream training or tracking."""
        addr = line * self.config.l2_line_bytes
        if self.config.l2_prefetch and self.ddr_base <= addr < self.ddr_limit:
            sample = self.age < VECTOR_SAMPLE_LIMIT
            self.age += sample
            self.training.append((self.home.loop.cycle + self.clock, line, sample))

    def step(self) -> None:
        """Advance the stream table and try the registered offer on a home edge."""
        cycle = self.home.loop.cycle
        if not self.config.l2_prefetch or cycle % self.clock:
            return
        if (
            not self.training
            and self.offer is None
            and self.fill_budget > 0
            and cycle < self.next_load
        ):
            return
        observed = None
        sample = False
        if self.training and cycle >= self.training[0][0]:
            _, observed, sample = self.training.popleft()
        advanced = [
            stream
            for stream in self.streams
            if stream is not None
            and observed == stream.line + 1
            and (sample or stream.confirmed)
        ]
        allocate = (
            sample
            and not advanced
            and not any(
                stream is not None and observed == stream.line
                for stream in self.streams
            )
        )
        loaded = self._load(cycle, allocate)
        # Both operations read the previous table entry. On a simultaneous
        # advance and load, the base and the last predicted line both move
        # by one, leaving the distance unchanged.
        if loaded is not None and all(entry is not loaded for entry in advanced):
            loaded.ahead += 1
        observed_next_page_ok = (
            observed is not None
            and self.ddr_base
            <= observed * self.config.l2_line_bytes
            < self.ddr_limit - self.page_bytes
        )
        for entry in advanced:
            assert observed is not None
            if observed % self.page_lines == 0:
                entry.page_history = min(2, entry.page_history + 1)
            entry.line, entry.confirmed, entry.track_only = observed, True, not sample
            entry.next_page_ok = observed_next_page_ok
            if entry is not loaded:
                entry.ahead = max(0, entry.ahead - 1)
        if allocate:
            assert observed is not None
            self.streams[self.victim] = VectorStream(
                observed, next_page_ok=observed_next_page_ok
            )
            self.victim = (self.victim + 1) % len(self.streams)

        if self.offer is not None:
            line, due = self.offer
            if cycle >= due and self.home.accept_prefetch(
                line, self.reserve, lambda ok: self._grant_prefetch(line)
            ):
                self.offer = None

    def _load(self, cycle: int, allocating: bool) -> VectorStream | None:
        if (
            self.offer is not None
            or len(self.live) >= self.config.l2_prefetch_inflight
            or (self.fill_budget > 0 and cycle < self.next_load)
        ):
            return None
        quiet = cycle >= self.demand_hold_until
        overlap = quiet and cycle < self.return_until
        self.home._room_sample()
        occupied = (
            self.home._prefetch_occupancy[0][1]
            if self.home.prefetch_room_delay_cycles
            else len(self.home.mshrs)
        ) + len(self.pending)
        if self.fill_budget == 0:
            enabled = self.home.prefetch_room(self.reserve)
        else:
            enabled = (
                (self.home.prefetch_room(self.reserve) or overlap)
                and occupied <= self.fill_budget - int(not overlap)
                and (quiet or occupied < self.config.l2_prefetch_inflight)
            )
        if not enabled:
            return None
        entry = next(
            (
                stream
                for stream in self.streams
                if stream is not None
                and stream.confirmed
                and not stream.track_only
                and stream.ahead < self.config.l2_prefetch_distance
                and (
                    stream.line % self.page_lines + stream.ahead + 1 < self.page_lines
                    or (
                        stream.page_history == 2
                        and stream.next_page_ok
                        and stream.ahead < 8
                    )
                )
            ),
            None,
        )
        if entry is None or allocating and entry is self.streams[self.victim]:
            return None
        line = entry.line + entry.ahead + 1
        self.next_load = cycle + self.interval * self.clock
        self.return_until = cycle
        if line not in self.live:
            self.live.add(line)
            self.pending.add(line)
            # Request register, endpoint, agent D arbiter and shared D arbiter.
            self.offer = (line, cycle + 4 * self.clock)
        return entry

    def _grant_prefetch(self, line: int) -> None:
        self.pending.remove(line)
        # Endpoint Done, two C selectors, completion release selector, U and
        # pf_resp_valid free the identity at G+8 (coherence_prefetch_agent).
        self.home.loop.after(8 * self.clock, lambda: self.live.remove(line))


def prime_resident_line(home: model.CacheLevel, address: int) -> None:
    """Install one clean line with the home's geometry and replacement state."""
    _, index, tag = home._set_and_tag(address)
    if home._find(index, tag) is not None:
        return
    way = home._victim(index)
    assert way is not None
    home._ways(index)[way] = model.CacheLine(tag=tag, valid=True)
    home._touch(index, way)


def gets_latency(config: model.ModelConfig, *, resident: bool) -> int:
    """Measure one dependent scalar GetS from its home D to the G handshake."""
    loop = model.EventLoop()
    memory = model.MemoryHierarchy(config, loop, coherent_home_type=VectorHome)
    home = memory.l2
    assert isinstance(home, VectorHome)
    address = config.soc.ddr_base
    if resident:
        prime_resident_line(home, address)
    grants: list[int] = []

    def complete(ok: bool) -> None:
        assert ok
        grants.append(loop.cycle)

    assert home.submit(model.Request(address, False, "l1d", 0, complete))
    while not loop.empty:
        loop.run_ready()
        loop.cycle += 1
    [cycle] = grants
    return cycle
