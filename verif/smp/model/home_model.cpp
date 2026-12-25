/*
 *    Copyright 2026 Two Sigma Open Source, LLC
 *
 *    Licensed under the Apache License, Version 2.0 (the "License");
 *    you may not use this file except in compliance with the License.
 *    You may obtain a copy of the License at
 *
 *        http://www.apache.org/licenses/LICENSE-2.0
 *
 *    Unless required by applicable law or agreed to in writing, software
 *    distributed under the License is distributed on an "AS IS" BASIS,
 *    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *    See the License for the specific language governing permissions and
 *    limitations under the License.
 */

/*
 * Explicit-state model of the two-hart coherence protocol.
 *
 * Two L1 data caches, their links, the shared home with its L2, one DMA
 * client and memory take atomic steps in any order. The program visits every
 * reachable state breadth first, checks eleven invariants and prints a
 * counterexample when one fails: a shortest run, except that the cycle of a
 * run that starves something need not be minimal. README.md in this directory
 * lists the invariants, the configurations, the reversible rules and the
 * bounds.
 *
 * Every copy of a 32-byte sector carries one bit: whether it equals the
 * newest version. A write makes every other copy old. No rule orders two old
 * versions, so this bit loses nothing that the invariants can observe.
 */

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <thread>
#include <unordered_set>
#include <utility>
#include <vector>

namespace
{

using u8 = std::uint8_t;
using u16 = std::uint16_t;
using u32 = std::uint32_t;
using u64 = std::uint64_t;

constexpr int kHarts = 2;
constexpr int kSlots = 2;   // Put slots per hart, each with its own home inbox
constexpr int kSectors = 2; // at most two sectors are modelled
constexpr int kWritebacks = 4;
constexpr int kWords = 9;     // the longest packed state, in 64-bit words
constexpr int kEndpoints = 2; // at most two request endpoints per hart

// Requesters at the home: hart * kEndpoints + endpoint, then three more.
constexpr int kAgent = 4; // cache-block management
constexpr int kDma = 5;
constexpr int kEvictor = 6; // misses of other lines that take this line's L2 way
constexpr int kClients = 7;

struct Config {
    std::string name;
    std::string about;
    int sectors = 1;
    bool same_line = false; // the two sectors are the halves of one 64-byte line
    bool one_way = false;   // the two lines share one way in L2 and in each L1D
    int endpoints = 1;      // request endpoints per hart
    bool pooled = false;    // any request may take any endpoint
    int stages = 0;         // register stages S of every link
    int buffer = 0;         // committed stores per hart; 0 lets a store start its request
    bool loads = true;
    bool overlap = false; // local reads that are prepared while the L1D writes
    bool zero = false;    // GetMZero
    bool cbo = false;     // cbo.clean and cbo.flush
    bool evict = false;   // misses of other lines take this line's L2 way
    bool reserve = false; // LR and SC
    bool dma = false;
    bool traffic = false; // other sets use write-back slots
    int fills = 8;
    int engines = 8;
    bool replay = false; // follow a packet log: see Replay
};

// Each rule can be reversed on its own. The names are the command-line names.
enum Rule : u32 {
    kOverlapRead = 1u << 0,
    kPutScope = 1u << 1,
    kAdmitSource = 1u << 2,
    kPutWaits = 1u << 3,
    kProbeAbsorb = 1u << 4,
    kStoreBorrow = 1u << 5,
    kWbResponse = 1u << 6,
    kWbTurn = 1u << 7,
    kProbeOneHart = 1u << 8,
    kForwardMiss = 1u << 9,
    kLrSample = 1u << 10,
    kTurnLost = 1u << 11,
    kSlotAtSend = 1u << 12,
    kSkipReply = 1u << 13,
    kCutOnHit = 1u << 14,
    kLrKept = 1u << 15,
    kVictimReadOne = 1u << 16,
    kNoFence = 1u << 17,
    kProbePassesAck = 1u << 18,
    kAbsorbOnLink = 1u << 19,
    kProbeShares = 1u << 20,
    kPutForgotten = 1u << 21,
    kPutPairByLine = 1u << 22,
    kFillMoves = 1u << 23,
    kLrReadProbe = 1u << 24,
};

enum Perm : u8 { kInvalid, kShared, kModified };
enum SlotState : u8 { kSlotIdle, kPresent, kAbsorbed, kSent };
enum Fate : u8 { kNoFate, kFateAbsorbed, kFateApplied };
enum Inbox : u8 { kBoxFree, kRoute, kLookup, kAckOwed };
enum ProbeState : u8 { kNoProbe, kProbeOnLink, kProbeHeld, kProbeTaken, kReplyOnLink };
enum ProbeOp : u8 { kProbeRead, kProbeInvalidate, kProbeSnapshot, kCheckSc };
enum Answer : u8 { kNoData, kData, kAbsorb, kWaitPut, kScGood, kScBad, kAbsorbLater };
enum WbState : u8 { kWbFree, kReserved, kFrozen, kWbSent };
enum Reservation : u8 { kNoReservation, kReservedSet, kDenied };
enum LrState : u8 { kNoLr, kLrWaits, kLrSampled, kScWaits };

enum Op : u8 {
    kNoOp,
    kGetS,
    kGetM,
    kGetMZero,
    kLr,
    kSc,
    kClean,
    kFlush,
    kEvict,
    kDmaRead,
    kDmaWrite,
};

// The life of a request, from its D packet to its U packet.
enum Stage : u8 {
    kIdle,
    kOffered,   // D is on the link or waits for the completion table
    kQueued,    // waits for its predecessors and for a tag decision
    kRecall,    // a fill recalls its victim, or a cbo recalls its own line
    kWriteBack, // a cbo waits for the response to its line's write
    kMemory,    // a fill reads memory
    kFilled,    // the line is in L2 and the request will be decided again
    kService,   // an engine recalls the other copies
    kGranting,  // G is on the link
    kGranted,   // G is at the L1D
    kDone,      // the L1D installed the grant and C is on the link
    kCompleted, // the home has C; only a replay tells this from kDone
    kReleasing, // U is on the link
};

struct Copy {
    u8 perm, fresh, current; // current: the home has this Modified copy's data
};

struct Slot {
    u8 state, sector, fresh;
    u8 fate;                       // what the home did with this Put
    u8 w;                          // W on the link: 1 alone, 2 before R, 3 after R
    u8 wa;                         // WA on the link: 1 applied, 2 absorbed
    u8 before_p;                   // that WA is ahead of P
    u8 box, box_sector, box_fresh; // the home inbox of this slot
};

struct Probe {
    u8 state, by, sector, op, answer, fresh, slot;
    u8 observed; // the reply's data was the newest version at its capture
};

struct Hart {
    Copy copy[kSectors];
    u8 sampled; // sectors with a load that sampled and can still be cut
    Slot put[kSlots];
    Probe probe;
    u8 store[2]; // committed stores in order, as sector + 1
    u8 read;     // a prepared local read: 1 valid, 2 older than its hart's store
    u8 lr, lr_sector, reservation, written; // written: another agent wrote after the sample
};

struct Request {
    u8 op, sector, stage;
    u8 before;  // earlier conflicting requests that have not been released
    u8 older;   // earlier requests that are still queued
    u8 waiting; // the last decision was refused for lack of a write-back slot
    u8 victim;  // line + 1 of the recalled line
    // The recall. One bit per hart, or per sector * 2 + hart.
    u8 check, high, closed, failed;
    u8 sent, seen, wait, wait_id, absorbed, absorb_id;
    u8 applied, applied_id, debt;
    u8 dirty, fresh; // per sector: recalled data, and its or the image's freshness
    u8 observed;     // a snapshot's data was the newest version during its service
    u8 superseded;   // a later Put replaces the snapshot's array update
};

struct Writeback {
    u8 state, owner, fresh; // owner: line, or 2 for another set
};

struct State {
    Hart hart[kHarts];
    Request request[kClients];
    u8 resident, dirty; // one bit per line
    u8 l2[kSectors];    // 0 old, 1 newest, 2 zeros of a GetMZero that has not written
    u8 memory;          // one bit per sector
    Writeback wb[kWritebacks];
};

enum Act : u8 {
    kActLoad,
    kActStore,
    kActZero,
    kActStoreHit,
    kActEvict,
    kActDrop,
    kActPush,
    kActPerform,
    kActAcquire,
    kActPrepare,
    kActFinishRead,
    kActLrHit,
    kActLr,
    kActSc,
    kActScFails,
    kActAdmit,
    kActHit,
    kActMiss,
    kActRefused,
    kActBlocked,
    kActSendW,
    kActTakeW,
    kActBind,
    kActToLookup,
    kActUpdate,
    kActSendWa,
    kActTakeWa,
    kActProbe,
    kActTakeP,
    kActCapture,
    kActAbsorbNow,
    kActReply,
    kActTakeR,
    kActAckAbsorbed,
    kActGrant,
    kActTakeG,
    kActInstall,
    kActComplete,
    kActRelease,
    kActTakeU,
    kActDetach,
    kActFill,
    kActCboDone,
    kActWrite,
    kActWriteDone,
    kActOtherTake,
    kActOtherDone,
    kActStray,
    kActCbo,
    kActEvictLine,
    kActDma,
};
constexpr int kActs = kActDma + 1;

struct Label {
    Act act;
    u8 a, b, c;
};

// What an edge means to the progress check.
enum Mark : u8 {
    kNoMark,
    kStoreDone0,
    kStoreDone1,
    kScDone0,
    kScDone1,
    kScDenied0,
    kScDenied1,
};

struct Next {
    State s;
    Label label;
    u8 group; // fairness class; 0 is a step that nothing obliges to happen
    u8 mark;
    int broken = 0; // the invariant that this step breaks
    const char *why = nullptr;
};

struct Verdict {
    int broken = 0;
    const char *why = nullptr;
};

// ---------------------------------------------------------------------------
// The protocol
// ---------------------------------------------------------------------------

class Model
{
  public:
    Model(Config config, u32 reversed) : cfg(std::move(config)), reversed_(reversed)
    {
        for (int h = 0; h < kHarts; h++)
            for (int e = 0; e < cfg.endpoints; e++)
                clients_.push_back(h * kEndpoints + e);
        if (cfg.cbo)
            clients_.push_back(kAgent);
        if (cfg.dma)
            clients_.push_back(kDma);
        if (cfg.evict)
            clients_.push_back(kEvictor);
        State s{};
        int bits = 0;
        visit(s, [&](u8 &, int width) { bits += width; });
        words_ = (bits + 63) / 64;
        if (words_ > kWords) {
            std::cerr << "a packed state needs " << words_ << " words\n";
            std::exit(2);
        }
    }

    const Config cfg;
    int words() const { return words_; }
    bool off(Rule rule) const { return reversed_ & rule; }
    State initial() const { return initial(cfg.one_way || cfg.cbo || cfg.evict); }
    // No L1D holds a line. A cold L2 holds none either.
    State initial(bool cold) const
    {
        State s{};
        for (int i = 0; i < cfg.sectors; i++) {
            s.memory |= 1 << i;
            if (!cold) {
                s.resident |= 1 << line(i);
                s.l2[i] = 1;
            }
        }
        return s;
    }

    // Fairness classes: a step that advances a request, decides it, probes
    // for it or acknowledges its absorbed Put, that advances a Put or looks it
    // up, serves a probe, drains stores, finishes a read, writes a line back
    // or answers another set's write.
    static int advances(int c) { return 1 + c; }
    static int decides(int c) { return 8 + c; } // and installs its grant
    static int probes(int c, int h) { return 15 + 2 * c + h; }
    static int acks(int c, int h) { return 29 + 2 * c + h; }
    static int puts(int h, int s) { return 43 + 2 * h + s; }
    static int lookups(int h, int s) { return 47 + 2 * h + s; }
    static int serves(int h) { return 51 + h; }
    static int drains(int h) { return 53 + h; }
    static int reads(int h) { return 55 + h; }
    static int writes(int l) { return 57 + l; }
    static constexpr int kOthers = 59;
    // Steps that share nothing are weakly fair: probe service, reads, memory.
    // The others compete for a link, an arbiter, a tag decision or an L1D that
    // rotates between its users, so they are strongly fair.
    static constexpr u64 kStrong = ((1ull << 51) - 2) | (3ull << 53);

    // Obligations: one bit for each request, Put (by hart and sector), hart
    // with a committed store, and hart with an LR/SC loop.
    static constexpr int kPutWork = kClients, kStoreWork = 11, kLoopWork = 13;
    static constexpr int kObligations = 15;
    static constexpr u32 kLoops = 3u << kLoopWork;

    u32 pending(const State &s) const
    {
        u32 mask = 0;
        for (int c : clients_)
            if (s.request[c].stage != kIdle)
                mask |= 1u << c;
        for (int h = 0; h < kHarts; h++) {
            for (const Slot &p : s.hart[h].put)
                if (p.state != kSlotIdle)
                    mask |= 1u << (kPutWork + 2 * h + p.sector);
            if (s.hart[h].store[0])
                mask |= 1u << (kStoreWork + h);
            if (cfg.reserve)
                mask |= 1u << (kLoopWork + h);
        }
        return mask;
    }

    // Nothing is outstanding: no request, Put, store or write of these lines.
    bool quiet(const State &s) const
    {
        bool writes = false;
        for (const Writeback &w : s.wb)
            writes |= w.state != kWbFree && w.owner < kSectors;
        return !writes && !(pending(s) & ~kLoops);
    }

    template <class Emit> void steps(const State &s, Emit &&emit) const
    {
        for (int h = 0; h < kHarts; h++) {
            hart_program(s, h, emit);
            hart_puts(s, h, emit);
            hart_probe(s, h, emit);
        }
        for (int c : clients_) {
            request_steps(s, c, emit);
            recall_steps(s, c, emit);
        }
        agent_steps(s, emit);
        writeback_steps(s, emit);
    }

    Verdict check(const State &s) const;
    void canonical(State &s) const;

    void pack(State &s, u64 *out) const
    {
        int word = 0, bit = 0;
        std::fill(out, out + words_, 0);
        visit(s, [&](u8 &value, int width) {
            out[word] |= u64(value) << bit;
            if (bit + width >= 64) {
                word++;
                if (bit + width > 64)
                    out[word] |= u64(value) >> (64 - bit);
                bit += width - 64;
            } else
                bit += width;
        });
    }

    void unpack(const u64 *in, State &s) const
    {
        int word = 0, bit = 0;
        s = State{};
        visit(s, [&](u8 &value, int width) {
            u64 v = in[word] >> bit;
            if (bit + width >= 64) {
                word++;
                if (bit + width > 64)
                    v |= in[word] << (64 - bit);
                bit += width - 64;
            } else
                bit += width;
            value = u8(v & ((1u << width) - 1));
        });
    }

    std::string sector_name(int s) const
    {
        if (cfg.same_line)
            return s ? "X.high" : "X.low";
        return s ? "Y" : "X";
    }
    std::string line_name(int l) const { return l ? "Y" : "X"; }
    std::string client_name(int c) const;
    std::string text(const Label &l) const;
    std::string packet(const State &before, const Label &l) const;
    std::string describe(const State &s) const;

  private:
    u32 reversed_;
    int words_ = 0;
    std::vector<int> clients_;

    int line(int sector) const { return cfg.same_line ? 0 : sector; }
    static int hart_of(int c) { return c < kAgent ? c / kEndpoints : -1; }
    static bool holds_line(int op) { return op == kGetMZero || op == kClean || op == kFlush; }
    static bool snapshot(int op) { return op == kDmaRead; }

    template <class F> void visit(State &s, F &&f) const;

    static void fail(Next &n, int invariant, const char *why)
    {
        if (!n.broken) {
            n.broken = invariant;
            n.why = why;
        }
    }
    static Next step(const State &s, Act act, int group, int a = 0, int b = 0, int c = 0)
    {
        Next n;
        n.s = s;
        n.label = {act, u8(a), u8(b), u8(c)};
        n.group = u8(group);
        n.mark = kNoMark;
        return n;
    }

    // --- shared bookkeeping ------------------------------------------------

    // Another agent's or this hart's write creates a version: every copy of
    // the sector becomes old. The writer then marks its own copy as newest.
    void new_version(Next &n, int sector, int writer) const
    {
        State &s = n.s;
        const u8 keep = u8(~(1u << sector));
        for (int h = 0; h < kHarts; h++) {
            Hart &hart = s.hart[h];
            if (h != writer) {
                if (hart.copy[sector].perm != kInvalid)
                    fail(n, 1, "a write is performed while another hart holds the sector");
                if (hart.sampled >> sector & 1)
                    fail(n, 10, "a write is performed before the other load queue was cut");
                if ((hart.lr == kLrSampled || hart.lr == kScWaits) && hart.lr_sector == sector)
                    hart.written = 1;
            }
            hart.copy[sector].fresh = 0;
            hart.copy[sector].current = 0;
            for (Slot &p : hart.put) {
                if (p.sector == sector)
                    p.fresh = 0;
                if (p.box_sector == sector)
                    p.box_fresh = 0;
            }
            if (hart.probe.sector == sector)
                hart.probe.fresh = 0;
        }
        for (int c : clients_)
            s.request[c].fresh &= keep;
        for (Writeback &w : s.wb)
            w.fresh &= keep;
        if (s.l2[sector] == 1)
            s.l2[sector] = 0;
        s.memory &= keep;
    }

    // The hart writes its Modified copy.
    void hart_write(Next &n, int h, int sector, bool base_matters = true) const
    {
        Copy &copy = n.s.hart[h].copy[sector];
        if (base_matters && !copy.fresh)
            fail(n, 2, "a store is written over an older version");
        new_version(n, sector, h);
        copy.perm = kModified;
        copy.fresh = 1;
        n.s.hart[h].sampled |= 1 << sector;
    }

    bool fenced(const Hart &hart, int k) const
    {
        const Probe &p = hart.probe;
        return !off(kNoFence) && (p.state == kProbeTaken || p.state == kReplyOnLink) &&
               p.answer == kWaitPut && p.slot == k;
    }
    bool slot_free(const Hart &hart, int k) const
    {
        return hart.put[k].state == kSlotIdle && !fenced(hart, k);
    }
    // The slots an eviction may take: the first free one, because the two are
    // alike. A replay follows the slot numbers of its log and tries both.
    template <class F> void each_free_slot(const Hart &hart, F &&use) const
    {
        for (int k = 0; k < kSlots; k++)
            if (slot_free(hart, k)) {
                use(k);
                if (!cfg.replay)
                    return;
            }
    }
    // A captured probe owns the L1D until its reply has left.
    bool probe_owns(const Hart &hart) const
    {
        return hart.probe.state == kProbeTaken && !off(kProbeShares);
    }
    // A live or fenced slot keeps the hart from requesting the sector.
    bool put_holds(const Hart &hart, int sector) const
    {
        for (int k = 0; k < kSlots; k++)
            if ((hart.put[k].state != kSlotIdle && hart.put[k].sector == sector) ||
                (fenced(hart, k) && hart.probe.sector == sector))
                return true;
        return false;
    }
    bool requested(const State &s, int h, int sector) const
    {
        for (int e = 0; e < cfg.endpoints; e++) {
            const Request &r = s.request[h * kEndpoints + e];
            if (r.stage != kIdle &&
                (r.sector == sector || (r.op == kGetMZero && line(r.sector) == line(sector))))
                return true;
        }
        return false;
    }
    // The client that may request this sector for a hart, or -1. With pooled
    // endpoints a hart still has one store, LR or SC outstanding at a time.
    // A log records D at the home, which can be after a probe took the L1D.
    int requester(const State &s, int h, int sector, bool store) const
    {
        const Hart &hart = s.hart[h];
        if ((probe_owns(hart) && !cfg.replay) || put_holds(hart, sector) || requested(s, h, sector))
            return -1;
        const int first = h * kEndpoints;
        if (!cfg.pooled) {
            const int c = store ? first : first + cfg.endpoints - 1;
            return s.request[c].stage == kIdle ? c : -1;
        }
        int free = -1;
        for (int c = first + cfg.endpoints - 1; c >= first; c--) {
            const Request &r = s.request[c];
            if (r.stage == kIdle)
                free = c;
            else if (store && r.op != kGetS)
                return -1;
        }
        return free;
    }

    // Move a resident copy out of the L1D. A dirty one freezes into slot k.
    void displace(Next &n, int h, int sector, int k) const
    {
        Hart &hart = n.s.hart[h];
        Copy &copy = hart.copy[sector];
        if (copy.perm == kModified && !copy.current) {
            Slot &p = hart.put[k]; // its home inbox is not the L1D's to clear
            p.state = kPresent;
            p.sector = u8(sector);
            p.fresh = copy.fresh;
            p.fate = kNoFate;
        }
        copy = Copy{};
    }
    static bool dirty(const Copy &copy) { return copy.perm == kModified && !copy.current; }

    // --- requests ----------------------------------------------------------

    static bool at_home(int stage) { return stage >= kQueued && stage <= kCompleted; }

    void begin(Next &n, int c, Op op, int sector) const
    {
        Request &r = n.s.request[c];
        r = Request{};
        r.op = op;
        r.sector = u8(sector);
        r.stage = kOffered;
        if (request_stages() == 0 || hart_of(c) < 0)
            admit(n, c);
    }
    // A replay sees D, G and U at the home only, so their links add nothing.
    int request_stages() const { return cfg.replay ? 0 : cfg.stages; }

    // The completion table accepts a D packet and orders it behind every
    // earlier request to its sector, or to its line if either holds the line.
    void admit(Next &n, int c) const
    {
        if (off(kAdmitSource) && hart_of(c) == 1)
            return;
        State &s = n.s;
        Request &r = s.request[c];
        r.stage = kQueued;
        for (int d : clients_) {
            const Request &q = s.request[d];
            if (d == c || !at_home(q.stage) || q.op == kEvict)
                continue;
            if (q.sector == r.sector ||
                (line(q.sector) == line(r.sector) && (holds_line(q.op) || holds_line(r.op))))
                r.before |= 1 << d;
            if (cfg.traffic && q.stage == kQueued)
                r.older |= 1 << d;
        }
    }
    void leave_queue(State &s, int c) const
    {
        s.request[c].waiting = 0;
        s.request[c].older = 0;
        for (int d : clients_)
            s.request[d].older &= u8(~(1u << c));
    }
    // U leaves the home: the successors of this request may be decided.
    void release(State &s, int c) const
    {
        for (int d : clients_)
            s.request[d].before &= u8(~(1u << c));
        if (request_stages() == 0 || hart_of(c) < 0)
            s.request[c] = Request{};
        else {
            const Request r = s.request[c];
            s.request[c] = Request{};
            s.request[c].op = r.op;
            s.request[c].sector = r.sector;
            s.request[c].stage = kReleasing;
        }
    }

    bool slot_available(const State &s) const
    {
        for (const Writeback &w : s.wb)
            if (w.state == kWbFree)
                return true;
        return false;
    }
    // The oldest request that was refused for lack of a slot takes the next
    // one. c is -1 for a miss of another set.
    bool turn(const State &s, int c) const
    {
        if (off(kWbTurn))
            return true;
        u8 waiting = 0;
        for (int d : clients_)
            waiting |= u8(s.request[d].waiting << d);
        if (!waiting)
            return true;
        return c >= 0 && (waiting >> c & 1) && !(s.request[c].older & waiting);
    }
    static bool filling(int stage)
    {
        return stage == kRecall || stage == kWriteBack || stage == kMemory;
    }
    // An engine pins its way from the hit until U.
    bool pinned(const State &s, int l) const
    {
        for (int d : clients_) {
            const Request &q = s.request[d];
            if (line(q.sector) == l && q.stage >= kService && q.stage <= kCompleted)
                return true;
        }
        return false;
    }
    bool inbox_holds(const State &s, int l) const
    {
        for (const Hart &hart : s.hart)
            for (const Slot &p : hart.put)
                if (p.box != kBoxFree && line(p.box_sector) == l)
                    return true;
        return false;
    }
    bool writeback_holds(const State &s, int l) const
    {
        for (const Writeback &w : s.wb)
            if (w.state != kWbFree && w.owner == l)
                return true;
        return false;
    }

    enum Decision { kBlocked, kNoSlot, kHit, kMiss };

    // The tag decision of request c. victim is the line that a miss evicts.
    Decision decide(const State &s, int c, int &victim) const
    {
        const Request &r = s.request[c];
        const int l = line(r.sector);
        const bool management = r.op == kClean || r.op == kFlush || r.op == kEvict;
        const bool wide = holds_line(r.op) && !off(kPutScope);
        victim = -1;
        if (writeback_holds(s, l))
            return kBlocked;
        int fills = 0, engines = 0;
        bool way_held = false;
        for (int d : clients_) {
            const Request &q = s.request[d];
            if (d == c)
                continue;
            if (filling(q.stage) && (line(q.sector) == l || q.victim == l + 1))
                return kBlocked;
            fills += filling(q.stage) || q.stage == kFilled;
            engines += q.stage == kService;
            way_held |= filling(q.stage) || (q.stage == kFilled && !off(kFillMoves));
        }
        for (const Hart &hart : s.hart)
            for (const Slot &p : hart.put)
                if (p.box != kBoxFree &&
                    (wide || r.op == kEvict ? line(p.box_sector) == l : p.box_sector == r.sector))
                    return kBlocked;
        const bool resident = s.resident >> l & 1;
        if (resident && !management)
            return engines < cfg.engines ? kHit : kBlocked;
        if (management) {
            victim = l;
            if (pinned(s, l) || (way_held && resident))
                return kBlocked;
        } else {
            if (way_held)
                return kBlocked;
            if (cfg.one_way && (s.resident >> (1 - l) & 1)) {
                victim = 1 - l;
                if (pinned(s, victim) || inbox_holds(s, victim) || writeback_holds(s, victim))
                    return kBlocked;
            }
        }
        if (fills >= cfg.fills)
            return kBlocked;
        if (victim >= 0 && (!slot_available(s) || !turn(s, c)))
            return kNoSlot;
        return kMiss;
    }

    void start_recall(Next &n, int c) const
    {
        Request &r = n.s.request[c];
        r.check = r.stage == kService && r.op == kSc;
        advance(n.s, c);
    }
    void start_service(Next &n, int c) const
    {
        State &s = n.s;
        Request &r = s.request[c];
        leave_queue(s, c);
        r.stage = kService;
        r.victim = 0;
        if (r.op != kGetMZero) {
            r.fresh = u8((s.l2[r.sector] == 1) << r.sector);
            if (snapshot(r.op))
                r.observed = s.l2[r.sector] == 1;
        }
        start_recall(n, c);
    }
    void start_fill(Next &n, int c, int victim) const
    {
        State &s = n.s;
        Request &r = s.request[c];
        leave_queue(s, c);
        if (victim < 0) {
            r.stage = kMemory;
            return;
        }
        for (Writeback &w : s.wb)
            if (w.state == kWbFree) {
                w = {kReserved, u8(victim), 0};
                break;
            }
        r.stage = kRecall;
        r.victim = u8(victim + 1);
        start_recall(n, c);
    }

    // --- the recall of one engine or fill ----------------------------------

    static bool recalling(const Request &r)
    {
        return (r.stage == kRecall || r.stage == kService) && !r.closed;
    }
    bool two_rounds(const Request &r) const
    {
        return cfg.same_line && (r.stage == kRecall || r.op == kGetMZero);
    }
    int round_sector(const Request &r) const
    {
        if (cfg.same_line)
            return two_rounds(r) ? r.high : r.sector;
        return r.stage == kRecall ? r.victim - 1 : r.sector;
    }
    // Which harts the present round probes, and how.
    bool needs(int c, const Request &r, int h, u8 &op) const
    {
        const bool self = hart_of(c) == h;
        op = kProbeRead;
        if (off(kProbeOneHart) && h == 1)
            return false;
        if (r.stage == kRecall) {
            if (r.op == kFlush)
                op = kProbeInvalidate;
            return !(off(kVictimReadOne) && h == 1);
        }
        if (r.check) {
            op = kCheckSc;
            return self;
        }
        switch (r.op) {
            case kDmaRead:
                op = kProbeSnapshot;
                return true;
            case kDmaWrite:
                op = kProbeInvalidate;
                return true;
            case kSc:
                if (!self)
                    op = kProbeInvalidate;
                return !r.failed;
            case kGetM:
                op = kProbeInvalidate;
                return !self;
            case kGetMZero:
                if (!self)
                    op = kProbeInvalidate;
                return !self || r.high;
            default:
                return !self;
        }
    }
    static u8 hart_debt(const Request &r, int h) { return (r.debt >> h | r.debt >> (2 + h)) & 1; }
    static bool answered(const Request &r, int h)
    {
        return (r.seen >> h & 1) && !(r.absorbed >> h & 1) && !(r.wait >> h & 1) &&
               !hart_debt(r, h);
    }
    // Whether the recall of request c claims the Put in an inbox.
    bool claims(const Request &r, int h, const Slot &p) const
    {
        if (!recalling(r) || p.box != kRoute || (r.failed && !r.check))
            return false;
        const bool pair = two_rounds(r);
        const int probed = round_sector(r);
        if (pair ? line(p.box_sector) != 0 : p.box_sector != probed)
            return false;
        return r.check || (pair && p.box_sector == 1 && !r.high) ||
               (p.box_sector == probed && (!(r.seen >> h & 1) || (r.wait >> h & 1)));
    }
    // Close every finished round. A round stays open while a hart owes its
    // reply, a named Put or an acknowledgement, or while a Put is about to
    // be claimed.
    void advance(State &s, int c) const
    {
        Request &r = s.request[c];
        while (recalling(r)) {
            u8 op = 0, owed = 0;
            for (int h = 0; h < kHarts; h++)
                if (needs(c, r, h, op) && !answered(r, h))
                    owed |= 1 << h;
            if (off(kSkipReply) && r.stage == kService && r.sent && r.dirty && owed &&
                !(owed & (owed - 1)))
                owed = 0;
            if (owed || r.debt)
                return;
            for (int h = 0; h < kHarts; h++)
                for (const Slot &p : s.hart[h].put)
                    if (claims(r, h, p))
                        return;
            r.sent = r.seen = 0;
            r.wait = r.wait_id = r.absorbed = r.absorb_id = 0;
            if (r.check)
                r.check = 0;
            else if (two_rounds(r) && !r.high)
                r.high = 1;
            else {
                r.closed = 1;
                r.high = r.applied = r.applied_id = 0;
            }
        }
    }
    void merge(Next &n, int c, int sector, bool fresh, bool observed) const
    {
        Request &r = n.s.request[c];
        if (r.dirty >> sector & 1)
            fail(n, 3, "one recall receives two dirty images of a sector");
        r.dirty |= 1 << sector;
        r.fresh = u8((r.fresh & ~(1u << sector)) | (unsigned(fresh) << sector));
        if (snapshot(r.op))
            r.observed = observed;
    }

    // The home takes the reply of hart h.
    void take_reply(Next &n, int h) const
    {
        State &s = n.s;
        const Probe p = s.hart[h].probe;
        s.hart[h].probe = Probe{};
        for (Slot &slot : s.hart[h].put)
            if (slot.w == 3)
                slot.w = 1;
        Request &r = s.request[p.by];
        const u8 bit = 1 << h;
        if (!recalling(r) || !(r.sent & bit) || (r.seen & bit) || round_sector(r) != p.sector) {
            fail(n, 5, "a reply matches no outstanding probe");
            return;
        }
        r.seen |= bit;
        const int lane = 2 * p.sector + h;
        switch (p.answer) {
            case kScBad:
                r.failed = 1;
                break;
            case kAbsorb:
                r.absorbed |= bit;
                r.absorb_id |= u8(p.slot << h);
                merge(n, p.by, p.sector, p.fresh, p.observed);
                break;
            case kData:
                merge(n, p.by, p.sector, p.fresh, p.observed);
                break;
            case kWaitPut:
                if (r.applied >> lane & 1) {
                    if ((r.applied_id >> lane & 1) != p.slot)
                        fail(n, 3, "a reply names a Put that the recall did not apply");
                } else {
                    r.wait |= bit;
                    r.wait_id |= u8(p.slot << h);
                }
                break;
            default:
                break;
        }
        advance(s, p.by);
    }

    // Structural and semantic form of "nothing is owed": every round of the
    // recall is closed and no Put of these sectors is unapplied. A failed SC
    // gets neither data nor permission, and a snapshot leaves the owner in
    // place, so a later Put owes them nothing.
    void check_settled(Next &n, int c, const char *why) const
    {
        const State &s = n.s;
        const Request &r = s.request[c];
        bool owed = !r.closed || r.sent || r.seen || r.wait || r.absorbed || r.debt;
        const bool whole = r.stage == kRecall || holds_line(r.op);
        for (int h = 0; h < kHarts; h++) {
            for (const Slot &p : s.hart[h].put) {
                const bool unapplied =
                    p.state == kPresent || (p.state == kSent && p.fate == kNoFate);
                const bool hit = r.stage == kRecall ? line(p.sector) == r.victim - 1
                                                    : (whole ? line(p.sector) == line(r.sector)
                                                             : p.sector == r.sector);
                owed |= unapplied && hit && !snapshot(r.op) && !r.failed;
            }
            const Probe &p = s.hart[h].probe;
            owed |= p.state != kNoProbe && p.by == c;
        }
        if (owed)
            fail(n, 6, why);
    }

    // --- grants ------------------------------------------------------------

    void grant(Next &n, int c) const
    {
        State &s = n.s;
        Request &r = s.request[c];
        const int i = r.sector;
        check_settled(n, c, "a grant leaves while a reply, a Put or an acknowledgement is owed");
        // Recalled data goes to the array before the grant.
        if (r.dirty && !r.superseded)
            for (int k = 0; k < cfg.sectors; k++)
                if (r.dirty >> k & 1) {
                    s.l2[k] = r.fresh >> k & 1;
                    s.dirty |= 1 << line(k);
                }
        if (r.op == kDmaRead) {
            if (!r.observed)
                fail(n, 2, "a DMA read returns data older than its request");
            release(s, c);
            return;
        }
        if (!r.failed && r.op != kGetMZero && !(r.fresh >> i & 1))
            fail(n, 2, "a grant carries an older version");
        if (r.op == kDmaWrite) {
            new_version(n, i, -1);
            s.l2[i] = 1;
            s.dirty |= 1 << line(i);
            release(s, c);
            return;
        }
        send_grant(s, c);
    }
    void send_grant(State &s, int c) const
    {
        Request &r = s.request[c];
        const u8 fresh = r.fresh & u8(1u << r.sector);
        const Request old = r;
        r = Request{};
        r.op = old.op;
        r.sector = old.sector;
        r.failed = old.failed;
        r.fresh = old.failed || old.op == kGetMZero ? 0 : fresh;
        r.stage = request_stages() ? kGranting : kGranted;
    }
    // G and U each have room for S packets to a hart.
    bool link_free(const State &s, int h, Stage kind) const
    {
        int busy = 0;
        for (int e = 0; e < cfg.endpoints; e++)
            busy += s.request[h * kEndpoints + e].stage == kind;
        return request_stages() == 0 || busy < request_stages();
    }

    template <class Emit> void request_steps(const State &s, int c, Emit &&emit) const
    {
        const Request &r = s.request[c];
        const int h = hart_of(c);
        const int go = advances(c);
        switch (r.stage) {
            case kOffered:
                if (!(off(kAdmitSource) && h == 1)) {
                    Next n = step(s, kActAdmit, go, c);
                    admit(n, c);
                    emit(n);
                }
                break;
            case kQueued:
                if (r.before)
                    break;
                [[fallthrough]];
            case kFilled:
                decision_steps(s, c, emit);
                break;
            case kRecall:
                if (r.closed) {
                    Next n = step(s, kActDetach, go, c);
                    detach(n, c);
                    emit(n);
                }
                break;
            case kWriteBack:
                if (!writeback_holds(s, line(r.sector))) {
                    Next n = step(s, kActCboDone, go, c);
                    if (s.memory != (1 << cfg.sectors) - 1)
                        fail(n, 2, "a cbo completes and memory holds an older version");
                    release(n.s, c);
                    emit(n);
                }
                break;
            case kMemory: {
                Next n = step(s, kActFill, go, c);
                fill(n, c);
                emit(n);
                break;
            }
            case kService:
                if (r.closed && (h < 0 || link_free(s, h, kGranting))) {
                    Next n = step(s, kActGrant, go, c);
                    grant(n, c);
                    emit(n);
                }
                break;
            case kGranting: {
                Next n = step(s, kActTakeG, go, c);
                n.s.request[c].stage = kGranted;
                emit(n);
                break;
            }
            case kGranted:
                install_step(s, c, emit);
                break;
            case kDone:
                if (cfg.replay) {
                    Next n = step(s, kActComplete, go, c);
                    n.s.request[c].stage = kCompleted;
                    emit(n);
                    break;
                }
                [[fallthrough]];
            case kCompleted:
                if (link_free(s, h, kReleasing)) {
                    Next n = step(s, kActRelease, go, c);
                    release(n.s, c);
                    emit(n);
                }
                break;
            case kReleasing: {
                Next n = step(s, kActTakeU, go, c);
                n.s.request[c] = Request{};
                emit(n);
                break;
            }
            default:
                break;
        }
    }

    template <class Emit> void decision_steps(const State &s, int c, Emit &&emit) const
    {
        int victim = -1;
        switch (decide(s, c, victim)) {
            case kHit: {
                Next n = step(s, kActHit, decides(c), c);
                start_service(n, c);
                emit(n);
                break;
            }
            case kMiss: {
                Next n = step(s, kActMiss, decides(c), c, victim + 1);
                start_fill(n, c, victim);
                emit(n);
                break;
            }
            case kNoSlot: {
                // The retry is served, and refused for lack of a slot.
                Next n = step(s, kActRefused, decides(c), c);
                n.s.request[c].waiting = 1;
                emit(n);
                break;
            }
            case kBlocked:
                if (s.request[c].waiting && off(kTurnLost)) {
                    Next n = step(s, kActBlocked, 0, c);
                    n.s.request[c].waiting = 0;
                    emit(n);
                }
                break;
        }
    }

    // The recall of a victim or of a cbo's line is complete.
    void detach(Next &n, int c) const
    {
        State &s = n.s;
        Request &r = s.request[c];
        const int l = r.victim - 1;
        check_settled(n, c, "a line leaves L2 while a reply, a Put or an acknowledgement is owed");
        const bool resident = s.resident >> l & 1;
        if (!resident && r.dirty)
            fail(n, 9, "an L1D held a line Modified that L2 does not have");
        const bool dirty = (resident && (s.dirty >> l & 1)) || r.dirty;
        u8 image = 0;
        for (int k = 0; k < cfg.sectors; k++)
            if (line(k) == l) {
                const u8 bit = u8(r.dirty >> k & 1 ? r.fresh >> k & 1 : s.l2[k] == 1);
                image |= u8(bit << k);
                if (resident)
                    s.l2[k] = bit;
            }
        for (Writeback &w : s.wb)
            if (w.state == kReserved && w.owner == l) {
                w = dirty ? Writeback{kFrozen, u8(l), image} : Writeback{};
                break;
            }
        s.dirty &= u8(~(1u << l));
        if (r.op != kClean) {
            s.resident &= u8(~(1u << l));
            for (int k = 0; k < cfg.sectors; k++)
                if (line(k) == l)
                    s.l2[k] = 0;
        }
        const Request old = r;
        r = Request{};
        if (old.op == kEvict)
            return;
        r.op = old.op;
        r.sector = old.sector;
        r.stage = old.op == kClean || old.op == kFlush ? kWriteBack : kMemory;
    }

    // Memory answers, or a GetMZero installs zeros without reading it.
    void fill(Next &n, int c) const
    {
        State &s = n.s;
        Request &r = s.request[c];
        const int l = line(r.sector);
        s.resident |= 1 << l;
        for (int k = 0; k < cfg.sectors; k++)
            if (line(k) == l)
                s.l2[k] = r.op == kGetMZero ? 2 : s.memory >> k & 1;
        if (r.op == kGetMZero)
            s.dirty |= 1 << l;
        r.stage = kFilled;
        if (off(kForwardMiss) && (r.op == kGetS || r.op == kLr || r.op == kGetM)) {
            r.fresh = u8((s.l2[r.sector] == 1) << r.sector);
            if (!r.fresh)
                fail(n, 2, "a grant carries an older version");
            send_grant(s, c);
        }
    }

    template <class Emit> void install_step(const State &s, int c, Emit &&emit) const
    {
        const Request &r = s.request[c];
        const int h = hart_of(c), i = r.sector;
        const Hart &hart = s.hart[h];
        const bool writes = r.op == kGetM || r.op == kGetMZero;
        // A store is written at the head of the buffer.
        if (probe_owns(hart) || (cfg.buffer && writes && hart.store[0] != i + 1))
            return;
        const bool replace = cfg.one_way && !r.failed && hart.copy[1 - i].perm != kInvalid;
        if (replace && dirty(hart.copy[1 - i]))
            each_free_slot(hart, [&](int k) { install(s, c, replace, k, emit); });
        else
            install(s, c, replace, 0, emit);
    }
    template <class Emit>
    void install(const State &s, int c, bool replace, int k, Emit &&emit) const
    {
        const Request &r = s.request[c];
        const int h = hart_of(c), i = r.sector;
        Next n = step(s, kActInstall, decides(c), c);
        Hart &m = n.s.hart[h];
        if (replace)
            displace(n, h, 1 - i, k);
        const bool fresh = r.fresh >> i & 1;
        if (!r.failed && r.op != kGetMZero && !fresh)
            fail(n, 2, "a grant installs an older version");
        switch (r.op) {
            case kLr:
                m.lr = kLrSampled;
                m.lr_sector = u8(i);
                m.reservation = m.reservation == kDenied ? kDenied : kReservedSet;
                m.written = 0;
                [[fallthrough]];
            case kGetS:
                m.copy[i] = {kShared, u8(fresh), 0};
                m.sampled |= 1 << i;
                break;
            case kGetM:
                m.copy[i] = {kModified, u8(fresh), 0};
                hart_write(n, h, i);
                pop_store(n, h);
                break;
            case kGetMZero:
                for (int j = 0; j < kSectors; j++) {
                    hart_write(n, h, j, false);
                    if (n.s.l2[j] == 2)
                        n.s.l2[j] = 1;
                }
                break;
            case kSc:
                if (r.failed) {
                    n.mark = m.reservation == kDenied ? u8(kScDenied0 + h) : u8(kNoMark);
                } else {
                    if (m.written)
                        fail(n, 8, "an SC succeeds after another agent wrote its reservation set");
                    m.copy[i] = {kModified, u8(fresh), 0};
                    hart_write(n, h, i);
                    n.mark = u8(kScDone0 + h);
                }
                end_loop(m);
                break;
            default:
                break;
        }
        Request &q = n.s.request[c];
        q.fresh = q.failed = 0;
        q.stage = kDone;
        emit(n);
    }
    static void end_loop(Hart &m)
    {
        m.lr = kNoLr;
        m.lr_sector = 0;
        m.reservation = kNoReservation;
        m.written = 0;
    }
    void pop_store(Next &n, int h) const
    {
        if (!cfg.buffer)
            return;
        Hart &hart = n.s.hart[h];
        hart.store[0] = hart.store[1];
        hart.store[1] = 0;
        n.mark = u8(kStoreDone0 + h);
    }

    // --- probes and acknowledgements that the home sends --------------------

    template <class Emit> void recall_steps(const State &s, int c, Emit &&emit) const
    {
        const Request &r = s.request[c];
        if (!recalling(r))
            return;
        for (int h = 0; h < kHarts; h++) {
            const u8 bit = 1 << h;
            u8 op = 0;
            if (needs(c, r, h, op) && !(r.sent & bit) && !ticket_taken(s, h)) {
                Next n = step(s, kActProbe, probes(c, h), c, h, op);
                n.s.request[c].sent |= bit;
                Probe &p = n.s.hart[h].probe;
                p = Probe{};
                p.state = cfg.stages ? kProbeOnLink : kProbeHeld;
                p.by = u8(c);
                p.sector = u8(round_sector(r));
                p.op = op;
                for (Slot &slot : n.s.hart[h].put)
                    slot.before_p = slot.wa != 0 && !off(kProbePassesAck);
                emit(n);
            }
            if ((r.absorbed & bit) && ack_link_free(s, h)) {
                Next n = step(s, kActAckAbsorbed, acks(c, h), c, h);
                Request &q = n.s.request[c];
                const int k = r.absorb_id >> h & 1;
                q.absorbed &= u8(~bit);
                q.absorb_id &= u8(~bit);
                send_ack(n, h, k, kFateAbsorbed);
                advance(n.s, c);
                emit(n);
            }
        }
    }
    // One probe per hart is outstanding until the hart has answered and every
    // Put and acknowledgement that belongs to the answer has passed.
    bool ticket_taken(const State &s, int h) const
    {
        if (s.hart[h].probe.state != kNoProbe)
            return true;
        for (int d : clients_) {
            const Request &q = s.request[d];
            if (recalling(q) && (q.sent >> h & 1) && !answered(q, h))
                return true;
        }
        return false;
    }
    bool ack_link_free(const State &s, int h) const
    {
        int busy = 0;
        for (const Slot &p : s.hart[h].put)
            busy += p.wa != 0;
        return cfg.stages == 0 || busy < cfg.stages;
    }
    void send_ack(Next &n, int h, int k, Fate kind) const
    {
        Slot &p = n.s.hart[h].put[k];
        if (p.wa)
            fail(n, 3, "a Put receives a second acknowledgement");
        if (cfg.stages)
            p.wa = kind == kFateApplied ? 1 : 2;
        else
            take_ack(n, h, k, kind);
    }
    // The L1D takes WA and frees the slot.
    void take_ack(Next &n, int h, int k, Fate kind) const
    {
        Slot &p = n.s.hart[h].put[k];
        const SlotState expected = kind == kFateApplied ? kSent : kAbsorbed;
        if (!off(kSlotAtSend)) {
            if (p.state != expected)
                fail(n, 3, "an acknowledgement matches no Put slot");
            if (p.fate != kind)
                fail(n, 3, "a Put is acknowledged without being absorbed or applied");
            const u8 box = p.box, box_sector = p.box_sector, box_fresh = p.box_fresh;
            p = Slot{};
            p.box = box;
            p.box_sector = box_sector;
            p.box_fresh = box_fresh;
        } else
            p.wa = p.before_p = 0;
    }

    // --- Puts ----------------------------------------------------------------

    // The reversed W rule: a Put waits while a matching demand is in service.
    bool demand_issued(const State &s, int sector) const
    {
        for (int c : clients_) {
            const Request &r = s.request[c];
            if (r.stage >= kService && r.stage <= kCompleted &&
                (r.sector == sector || (holds_line(r.op) && line(r.sector) == line(sector))))
                return true;
        }
        return false;
    }
    void take_put(Next &n, int h, int k) const
    {
        Slot &p = n.s.hart[h].put[k];
        if (p.box != kBoxFree)
            fail(n, 4, "a Put arrives and its inbox is taken");
        p.w = 0;
        p.box = kRoute;
        p.box_sector = p.sector;
        p.box_fresh = p.fresh;
        if (off(kSlotAtSend)) {
            p.state = kSlotIdle;
            p.sector = p.fresh = 0;
        }
    }

    template <class Emit> void hart_puts(const State &s, int h, Emit &&emit) const
    {
        const Hart &hart = s.hart[h];
        const bool held = off(kPutWaits); // W can wait at the home
        int busy = 0;
        for (const Slot &p : hart.put)
            busy += p.w != 0;
        for (int k = 0; k < kSlots; k++) {
            const Slot &p = hart.put[k];
            const int i = p.sector, b = p.box_sector;
            if (p.state == kPresent && (held ? busy == 0 : cfg.stages == 0 || busy < cfg.stages)) {
                Next n = step(s, kActSendW, puts(h, i), h, i, k);
                Slot &q = n.s.hart[h].put[k];
                q.state = kSent;
                if (cfg.stages || held)
                    q.w = hart.probe.state == kReplyOnLink ? 3 : 1;
                else
                    take_put(n, h, k);
                emit(n);
            }
            if (p.w && p.w != 3 && !(held && demand_issued(s, i))) {
                Next n = step(s, kActTakeW, puts(h, i), h, i, k);
                take_put(n, h, k);
                emit(n);
            }
            if (p.wa) {
                Next n = step(s, kActTakeWa, puts(h, i), h, i, k);
                take_ack(n, h, k, p.wa == 1 ? kFateApplied : kFateAbsorbed);
                emit(n);
            }
            if (p.box == kRoute)
                route_step(s, h, k, emit);
            if (p.box == kLookup && !lookup_blocked(s, h, k)) {
                Next n = step(s, kActUpdate, lookups(h, b), h, b, k);
                Slot &q = n.s.hart[h].put[k];
                if (!(s.resident >> line(b) & 1))
                    fail(n, 9, "a Put finds its line absent from L2");
                n.s.l2[b] = p.box_fresh;
                n.s.dirty |= 1 << line(b);
                apply_put(n, q);
                emit(n);
            }
            if (p.box == kAckOwed && ack_link_free(s, h)) {
                Next n = step(s, kActSendWa, puts(h, b), h, b, k);
                Slot &q = n.s.hart[h].put[k];
                q.box = kBoxFree;
                q.box_sector = q.box_fresh = 0;
                send_ack(n, h, k, kFateApplied);
                for (int c : clients_) {
                    Request &r = n.s.request[c];
                    for (int j = 0; j < cfg.sectors; j++) {
                        const int lane = 2 * j + h;
                        if (!(r.debt >> lane & 1) || (r.applied_id >> lane & 1) != k)
                            continue;
                        r.debt &= u8(~(1u << lane));
                        if (off(kPutForgotten))
                            r.applied &= u8(~(1u << lane));
                    }
                    advance(n.s, c);
                }
                emit(n);
            }
        }
    }
    void apply_put(Next &n, Slot &p) const
    {
        if (!off(kSlotAtSend)) {
            if (p.fate != kNoFate)
                fail(n, 3, "a Put is both absorbed and applied, or applied twice");
            p.fate = kFateApplied;
        }
        p.box = kAckOwed;
    }
    template <class Emit> void route_step(const State &s, int h, int k, Emit &&emit) const
    {
        const Slot &p = s.hart[h].put[k];
        const int b = p.box_sector;
        for (int c : clients_) {
            if (!claims(s.request[c], h, p))
                continue;
            Next n = step(s, kActBind, puts(h, b), h, b, c);
            Request &r = n.s.request[c];
            const int lane = 2 * b + h;
            apply_put(n, n.s.hart[h].put[k]);
            merge(n, c, b, p.box_fresh, p.box_fresh);
            r.applied |= 1 << lane;
            r.applied_id = u8((r.applied_id & ~(1u << lane)) | (unsigned(k) << lane));
            r.debt |= 1 << lane;
            if ((r.wait >> h & 1) && round_sector(r) == b) {
                if ((r.wait_id >> h & 1) != k)
                    fail(n, 3, "a recall that waits for one Put receives another");
                r.wait &= u8(~(1u << h));
                r.wait_id &= u8(~(1u << h));
            }
            advance(n.s, c);
            emit(n);
            return;
        }
        Next n = step(s, kActToLookup, puts(h, b), h, b, k);
        n.s.hart[h].put[k].box = kLookup;
        for (int c : clients_) {
            Request &r = n.s.request[c];
            if (r.stage == kService && snapshot(r.op) && r.sector == b)
                r.superseded = 1;
        }
        emit(n);
    }
    bool lookup_blocked(const State &s, int h, int k) const
    {
        const Slot &put = s.hart[h].put[k];
        const int l = line(put.box_sector);
        if (writeback_holds(s, l))
            return true;
        if (off(kPutPairByLine))
            for (const Hart &hart : s.hart)
                for (const Slot &p : hart.put)
                    if (&p != &put && p.box != kBoxFree && line(p.box_sector) == l)
                        return true;
        for (int c : clients_) {
            const Request &r = s.request[c];
            if (filling(r.stage) && (line(r.sector) == l || r.victim == l + 1) &&
                (s.resident >> l & 1))
                return true;
        }
        return false;
    }

    // --- the L1D's probe service -------------------------------------------

    template <class Emit> void hart_probe(const State &s, int h, Emit &&emit) const
    {
        const Hart &hart = s.hart[h];
        const Probe &p = hart.probe;
        const int go = serves(h);
        if (p.state == kProbeOnLink) {
            // P never passes a WA that left before it.
            for (const Slot &slot : hart.put)
                if (slot.before_p)
                    return;
            Next n = step(s, kActTakeP, go, h, p.sector, p.op);
            n.s.hart[h].probe.state = kProbeHeld;
            emit(n);
        } else if (p.state == kProbeHeld) {
            // The L1D finishes the read it has started.
            if (hart.read)
                return;
            Next n = step(s, kActCapture, go, h, p.sector, p.op);
            capture(n, h);
            emit(n);
        } else if (p.state == kProbeTaken && p.answer == kAbsorbLater) {
            // The reversed rule: wait until the frozen Put can be taken back.
            const Slot &slot = hart.put[p.slot];
            if (slot.state == kPresent) {
                Next n = step(s, kActAbsorbNow, go, h, p.sector);
                absorb(n, h, p.slot);
                emit(n);
            }
        } else if (p.state == kProbeTaken) {
            Next n = step(s, kActReply, go, h, p.sector, p.answer);
            if (cfg.stages) {
                n.s.hart[h].probe.state = kReplyOnLink;
                for (Slot &slot : n.s.hart[h].put)
                    if (slot.w)
                        slot.w = 2;
            } else
                take_reply(n, h);
            emit(n);
        } else if (p.state == kReplyOnLink) {
            // R and W keep their order.
            for (const Slot &slot : hart.put)
                if (slot.w == 2)
                    return;
            Next n = step(s, kActTakeR, go, h, p.sector, p.answer);
            take_reply(n, h);
            emit(n);
        }
    }
    void absorb(Next &n, int h, int k) const
    {
        Hart &hart = n.s.hart[h];
        Slot &slot = hart.put[k];
        if (slot.fate != kNoFate)
            fail(n, 3, "a Put is absorbed after it was applied");
        slot.state = kAbsorbed;
        slot.fate = kFateAbsorbed;
        hart.probe.answer = kAbsorb;
        hart.probe.fresh = hart.probe.observed = slot.fresh;
    }
    // One decision, on the edge that captures the probe.
    void capture(Next &n, int h) const
    {
        Hart &hart = n.s.hart[h];
        Probe &p = hart.probe;
        const int i = p.sector;
        Copy &copy = hart.copy[i];
        p.state = kProbeTaken;
        p.slot = 0;
        if (p.op == kCheckSc) {
            p.answer = hart.lr == kScWaits && hart.reservation == kReservedSet ? kScGood : kScBad;
            return;
        }
        if (p.op == kProbeInvalidate && !(off(kCutOnHit) && copy.perm == kInvalid)) {
            // The cut reaches the load queue even when the L1D misses.
            hart.sampled &= u8(~(1u << i));
            if (hart.lr == kLrWaits && hart.lr_sector == i && off(kLrSample))
                hart.reservation = kDenied;
            if ((hart.lr == kLrSampled || hart.lr == kScWaits) && hart.lr_sector == i &&
                !off(kLrKept))
                hart.reservation = kNoReservation;
        }
        if (p.op == kProbeRead && hart.lr != kNoLr && hart.lr_sector == i && off(kLrReadProbe))
            hart.reservation = kDenied;
        for (int k = 0; k < kSlots; k++) {
            Slot &slot = hart.put[k];
            if (slot.state == kSlotIdle || slot.sector != i)
                continue;
            if (slot.state == kAbsorbed)
                fail(n, 3, "a probe finds a Put that another recall absorbed");
            if (copy.perm != kInvalid)
                fail(n, 3, "a sector is resident while its Put is frozen");
            p.slot = u8(k);
            if (off(kProbeAbsorb)) {
                p.answer = kAbsorbLater;
            } else if (slot.state == kPresent || (off(kAbsorbOnLink) && slot.w)) {
                absorb(n, h, k);
            } else
                p.answer = kWaitPut;
            return;
        }
        p.answer = kNoData;
        if (copy.perm == kModified && !(p.op == kProbeSnapshot && copy.current)) {
            p.answer = kData;
            p.fresh = p.observed = copy.fresh;
        }
        if (p.op == kProbeInvalidate)
            copy = Copy{};
        else if (p.op == kProbeSnapshot)
            copy.current = copy.perm == kModified;
        else if (copy.perm == kModified)
            copy = {kShared, copy.fresh, 0};
    }

    // --- what the hart's program does ----------------------------------------

    template <class Emit> void hart_program(const State &s, int h, Emit &&emit) const
    {
        const Hart &hart = s.hart[h];
        // No other access separates an LR from its SC, except in a replay.
        const bool plain = hart.lr == kNoLr || cfg.replay;
        for (int i = 0; i < cfg.sectors; i++) {
            const u8 perm = hart.copy[i].perm;
            const bool buffered = hart.store[0] == i + 1 || hart.store[1] == i + 1;
            if (cfg.loads && plain && perm == kInvalid && !buffered)
                if (const int c = requester(s, h, i, false); c >= 0)
                    ask(emit, s, kActLoad, c, kGetS, i);
            if (!cfg.buffer && plain && perm != kModified)
                if (const int c = requester(s, h, i, true); c >= 0)
                    ask(emit, s, kActStore, c, kGetM, i);
            if (!probe_owns(hart))
                local_steps(s, h, i, plain, emit);
            if (cfg.buffer && !hart.store[cfg.buffer - 1]) {
                Next n = step(s, kActPush, 0, h, i);
                Hart &m = n.s.hart[h];
                m.store[m.store[0] ? 1 : 0] = u8(i + 1);
                // A push cancels a prepared read of its sector.
                if (m.read)
                    m.read = off(kOverlapRead) ? 2 : 0;
                emit(n);
            }
            if (cfg.reserve)
                reserve_steps(s, h, i, emit);
        }
        if (cfg.zero && plain && hart.copy[0].perm != kModified && requester(s, h, 1, true) >= 0)
            if (const int c = requester(s, h, 0, true); c >= 0)
                ask(emit, s, kActZero, c, kGetMZero, 0);
        if (cfg.buffer && hart.store[0] && !probe_owns(hart))
            drain_store(s, h, emit);
        // A probe that has arrived goes before the next local read.
        if (cfg.overlap && hart.copy[0].perm != kInvalid && !hart.read && !hart.store[0] &&
            hart.probe.state != kProbeHeld && !probe_owns(hart)) {
            Next n = step(s, kActPrepare, 0, h);
            n.s.hart[h].read = 1;
            emit(n);
        }
        if (hart.read) {
            Next n = step(s, kActFinishRead, reads(h), h);
            if (hart.read == 2)
                fail(n, 2, "a read returns data older than its own hart's store");
            n.s.hart[h].read = 0;
            emit(n);
        }
    }
    Next request(const State &s, Act act, int c, Op op, int sector, int group = 0) const
    {
        Next n = step(s, act, group, hart_of(c), sector);
        begin(n, c, op, sector);
        return n;
    }
    template <class Emit, class... Args> void ask(Emit &&emit, const Args &...args) const
    {
        Next n = request(args...);
        emit(n);
    }

    // A store hit, and the loss of a copy at any time.
    template <class Emit>
    void local_steps(const State &s, int h, int i, bool plain, Emit &&emit) const
    {
        const Hart &hart = s.hart[h];
        const Copy &copy = hart.copy[i];
        if (!cfg.buffer && plain && copy.perm == kModified) {
            Next n = step(s, kActStoreHit, 0, h, i);
            hart_write(n, h, i);
            emit(n);
        }
        if (copy.perm == kInvalid)
            return;
        if (!dirty(copy)) {
            Next n = step(s, kActDrop, 0, h, i);
            displace(n, h, i, 0);
            emit(n);
        } else
            each_free_slot(hart, [&](int k) {
                Next n = step(s, kActEvict, 0, h, i, k);
                displace(n, h, i, k);
                emit(n);
            });
    }

    // The oldest store writes a Modified copy or requests one. With the limit
    // reversed, the younger store may own its line first.
    template <class Emit> void drain_store(const State &s, int h, Emit &&emit) const
    {
        const Hart &hart = s.hart[h];
        const int i = hart.store[0] - 1;
        if (hart.copy[i].perm == kModified) {
            Next n = step(s, kActPerform, drains(h), h, i);
            hart_write(n, h, i);
            pop_store(n, h);
            emit(n);
        } else if (const int c = requester(s, h, i, true); c >= 0)
            ask(emit, s, kActAcquire, c, kGetM, i, drains(h));
        if (off(kStoreBorrow) && hart.store[1] && hart.store[1] != hart.store[0]) {
            const int j = hart.store[1] - 1;
            const int c = requester(s, h, j, false);
            if (hart.copy[j].perm != kModified && c >= 0)
                ask(emit, s, kActAcquire, c, kGetM, j);
        }
    }

    // An LR/SC loop. SC always goes to the home when it has a reservation. In
    // a log it may have lost the reservation while D was on the link.
    template <class Emit> void reserve_steps(const State &s, int h, int i, Emit &&emit) const
    {
        const Hart &hart = s.hart[h];
        if (hart.lr == kNoLr) {
            if (hart.copy[i].perm != kInvalid && !probe_owns(hart) &&
                s.request[h * kEndpoints].stage == kIdle) {
                Next n = step(s, kActLrHit, 0, h, i);
                Hart &m = n.s.hart[h];
                m.lr = kLrSampled;
                m.lr_sector = u8(i);
                m.reservation = kReservedSet;
                m.written = 0;
                emit(n);
            } else if (const int c = requester(s, h, i, true);
                       hart.copy[i].perm == kInvalid && c >= 0) {
                Next n = request(s, kActLr, c, kLr, i);
                n.s.hart[h].lr = kLrWaits;
                n.s.hart[h].lr_sector = u8(i);
                emit(n);
            }
        } else if (hart.lr == kLrSampled && hart.lr_sector == i) {
            if (hart.reservation != kReservedSet) {
                Next n = step(s, kActScFails, 0, h, i);
                if (hart.reservation == kDenied)
                    n.mark = u8(kScDenied0 + h);
                end_loop(n.s.hart[h]);
                emit(n);
            }
            const int c = requester(s, h, i, true);
            if (c >= 0 && (hart.reservation == kReservedSet || cfg.replay)) {
                Next n = request(s, kActSc, c, kSc, i);
                n.s.hart[h].lr = kScWaits;
                emit(n);
            }
        }
    }

    // --- cache-block management, evictions, DMA, write-backs ------------------

    template <class Emit> void agent_steps(const State &s, Emit &&emit) const
    {
        if (cfg.cbo && s.request[kAgent].stage == kIdle)
            for (Op op : {kClean, kFlush}) {
                Next n = step(s, kActCbo, 0, op);
                begin(n, kAgent, op, 0);
                emit(n);
            }
        if (cfg.evict && s.request[kEvictor].stage == kIdle && (s.resident & 1)) {
            // Only the eviction is modelled: the miss belongs to another line.
            Next n = step(s, kActEvictLine, 0);
            n.s.request[kEvictor].op = kEvict;
            int victim = -1;
            if (decide(n.s, kEvictor, victim) == kMiss) {
                start_fill(n, kEvictor, victim);
                emit(n);
            }
        }
        if (cfg.dma && s.request[kDma].stage == kIdle)
            for (int i = 0; i < cfg.sectors; i++)
                for (Op op : {kDmaRead, kDmaWrite}) {
                    Next n = step(s, kActDma, 0, op, i);
                    begin(n, kDma, op, i);
                    emit(n);
                }
    }

    template <class Emit> void writeback_steps(const State &s, Emit &&emit) const
    {
        bool taken = false, answered_other = false;
        for (int k = 0; k < kWritebacks; k++) {
            const Writeback &w = s.wb[k];
            if (w.state == kFrozen) {
                Next n = step(s, kActWrite, writes(w.owner), w.owner);
                n.s.wb[k].state = kWbSent;
                emit(n);
            }
            if (w.state == kWbSent && w.owner < kSectors) {
                Next n = step(s, kActWriteDone, writes(w.owner), w.owner);
                for (int j = 0; j < cfg.sectors; j++)
                    if (line(j) == w.owner)
                        n.s.memory =
                            u8((n.s.memory & ~(1u << j)) | (unsigned(w.fresh >> j & 1) << j));
                n.s.wb[k] = Writeback{};
                emit(n);
            }
            if (w.state == kWbSent && w.owner == kSectors && !answered_other) {
                answered_other = true;
                Next n = step(s, kActOtherDone, kOthers);
                n.s.wb[k] = Writeback{};
                emit(n);
            }
            if (cfg.traffic && w.state == kWbFree && !taken && turn(s, -1)) {
                taken = true;
                Next n = step(s, kActOtherTake, 0);
                n.s.wb[k] = {kWbSent, kSectors, 0};
                emit(n);
            }
            // A response that names a slot whose write was not sent. The home
            // ignores it and raises its fault, so it changes no state here.
            if (off(kWbResponse) && (w.state == kReserved || w.state == kFrozen)) {
                Next n = step(s, kActStray, 0, w.owner);
                n.s.wb[k] = Writeback{};
                fail(n, 7, "a response frees a write-back slot whose write was not sent");
                emit(n);
            }
        }
    }
};

template <class F> void Model::visit(State &s, F &&f) const
{
    const int n = cfg.sectors;
    const bool two = n > 1;
    for (Hart &h : s.hart) {
        for (int i = 0; i < n; i++) {
            f(h.copy[i].perm, 2);
            f(h.copy[i].fresh, 1);
            if (cfg.dma)
                f(h.copy[i].current, 1);
        }
        f(h.sampled, n);
        for (Slot &p : h.put) {
            f(p.state, 2);
            f(p.fresh, 1);
            f(p.fate, 2);
            f(p.box, 2);
            f(p.box_fresh, 1);
            if (two) {
                f(p.sector, 1);
                f(p.box_sector, 1);
            }
            if (cfg.stages || off(kPutWaits))
                f(p.w, 2);
            if (cfg.stages) {
                f(p.wa, 2);
                f(p.before_p, 1);
            }
        }
        f(h.probe.state, 3);
        f(h.probe.by, 3);
        f(h.probe.op, 2);
        f(h.probe.answer, 3);
        f(h.probe.fresh, 1);
        f(h.probe.slot, 1);
        if (cfg.dma)
            f(h.probe.observed, 1);
        if (two)
            f(h.probe.sector, 1);
        for (int i = 0; i < cfg.buffer; i++)
            f(h.store[i], 2);
        if (cfg.overlap)
            f(h.read, 2);
        if (cfg.reserve) {
            f(h.lr, 2);
            f(h.reservation, 2);
            f(h.written, 1);
            if (two)
                f(h.lr_sector, 1);
        }
    }
    for (int c : clients_) {
        Request &r = s.request[c];
        f(r.op, 4);
        f(r.stage, 4);
        if (two)
            f(r.sector, 1);
        f(r.before, kClients);
        if (cfg.traffic) {
            f(r.older, kClients);
            f(r.waiting, 1);
        }
        f(r.victim, 2);
        if (cfg.reserve)
            f(r.check, 1);
        if (cfg.same_line)
            f(r.high, 1);
        f(r.closed, 1);
        if (cfg.reserve)
            f(r.failed, 1);
        f(r.sent, 2);
        f(r.seen, 2);
        f(r.wait, 2);
        f(r.wait_id, 2);
        f(r.absorbed, 2);
        f(r.absorb_id, 2);
        f(r.applied, 2 * n);
        f(r.applied_id, 2 * n);
        f(r.debt, 2 * n);
        f(r.dirty, n);
        f(r.fresh, n);
        if (cfg.dma) {
            f(r.observed, 1);
            f(r.superseded, 1);
        }
    }
    if (cfg.one_way || cfg.cbo || cfg.evict) {
        f(s.resident, n);
        for (Writeback &w : s.wb) {
            f(w.state, 2);
            f(w.owner, 2);
            f(w.fresh, n);
        }
    } else if (words_ != 0)
        s.resident = u8((1u << (cfg.same_line ? 1 : n)) - 1);
    f(s.dirty, n);
    for (int i = 0; i < n; i++)
        f(s.l2[i], 2);
    f(s.memory, n);
}

// The two Put slots of a hart are alike, and so are the four write-back
// slots: a state is stored with them in one fixed order.
void Model::canonical(State &s) const
{
    std::stable_sort(s.wb, s.wb + kWritebacks, [](const Writeback &a, const Writeback &b) {
        return (a.state << 4 | a.owner << 2 | a.fresh) > (b.state << 4 | b.owner << 2 | b.fresh);
    });
    if (cfg.replay)
        return; // a log names its Put slots
    for (int h = 0; h < kHarts; h++) {
        Hart &hart = s.hart[h];
        auto key = [&](int k) {
            const Slot &p = hart.put[k];
            u64 v = p.state;
            for (u8 x : {p.sector,
                         p.fresh,
                         p.fate,
                         p.w,
                         p.wa,
                         p.before_p,
                         p.box,
                         p.box_sector,
                         p.box_fresh})
                v = v << 2 | x;
            v = v << 1 | (hart.probe.answer >= kAbsorb && hart.probe.slot == k);
            for (int c : clients_) {
                const Request &r = s.request[c];
                v = v << 1 | ((r.wait >> h & 1) && (r.wait_id >> h & 1) == k);
                v = v << 1 | ((r.absorbed >> h & 1) && (r.absorb_id >> h & 1) == k);
                for (int lane = h; lane < 4; lane += 2)
                    v = v << 1 | ((r.applied >> lane & 1) && (r.applied_id >> lane & 1) == k);
            }
            return v;
        };
        if (key(0) >= key(1))
            continue;
        std::swap(hart.put[0], hart.put[1]);
        if (hart.probe.answer == kAbsorb || hart.probe.answer == kWaitPut ||
            hart.probe.answer == kAbsorbLater)
            hart.probe.slot ^= 1;
        for (int c : clients_) {
            Request &r = s.request[c];
            r.wait_id ^= r.wait & (1 << h);
            r.absorb_id ^= r.absorbed & (1 << h);
            r.applied_id ^= r.applied & (5 << h);
        }
    }
}

Verdict Model::check(const State &s) const
{
    for (int i = 0; i < cfg.sectors; i++) {
        const Copy &a = s.hart[0].copy[i], &b = s.hart[1].copy[i];
        if ((a.perm == kModified && b.perm != kInvalid) ||
            (b.perm == kModified && a.perm != kInvalid))
            return {1, "one hart holds a sector Modified while the other holds it too"};
        bool held = (s.memory >> i & 1) || ((s.resident >> line(i) & 1) && s.l2[i] == 1);
        for (const Hart &hart : s.hart) {
            const Copy &copy = hart.copy[i];
            if (copy.perm != kInvalid && !copy.fresh)
                return {2, "an L1D copy is older than the newest version"};
            held |= copy.perm == kModified;
            for (const Slot &p : hart.put) {
                held |= p.fresh && p.sector == i && p.fate == kNoFate && p.state != kSlotIdle;
                held |= p.box != kBoxFree && p.box != kAckOwed && p.box_sector == i && p.box_fresh;
            }
            const Probe &p = hart.probe;
            held |= p.state != kNoProbe && p.sector == i && p.fresh;
            if (copy.perm == kModified && !(s.resident >> line(i) & 1))
                return {9, "a line is Modified in an L1D and absent from L2"};
        }
        for (int c : clients_) {
            const Request &r = s.request[c];
            held |= (r.stage == kService || r.stage == kRecall) && (r.dirty >> i & 1) &&
                    (r.fresh >> i & 1) && !r.superseded;
        }
        for (const Writeback &w : s.wb)
            held |= w.state >= kFrozen && w.owner == line(i) && (w.fresh >> i & 1);
        if (!held)
            return {2, "no cache, packet or memory holds the newest version"};
    }
    int reserved = 0, recalls = 0;
    for (const Writeback &w : s.wb)
        reserved += w.state == kReserved;
    for (int c : clients_) {
        const Request &r = s.request[c];
        recalls += r.stage == kRecall;
        if (!recalling(r))
            continue;
        for (int h = 0; h < kHarts; h++) {
            u8 op = 0;
            const bool need = needs(c, r, h, op), sent = r.sent >> h & 1, seen = r.seen >> h & 1;
            if ((answered(r, h) && !seen) || (seen && !sent) || (sent && !need))
                return {5, "a recall's done, seen, sent and need sets are not nested"};
        }
    }
    if (reserved != recalls)
        return {7, "the write-back slots do not add up"};
    for (const Hart &hart : s.hart)
        for (const Slot &p : hart.put)
            if (p.state == kSlotIdle && !off(kSlotAtSend) && (p.box != kBoxFree || p.w || p.wa))
                return {3, "a packet of a Put outlives its slot"};
    return {};
}

// ---------------------------------------------------------------------------
// Text
// ---------------------------------------------------------------------------

// Requests and their grants, as hw/rtl/lib/cache/coherence_pkg.sv names them.
const char *const kOpNames[] = {"",
                                "GetS",
                                "GetM",
                                "GetMZero",
                                "LoadReserved",
                                "StoreConditional",
                                "CleanBlock",
                                "FlushBlock",
                                "",
                                "DMARead",
                                "DMAWrite"};
const char *const kGrantNames[] = {"",
                                   "GrantS",
                                   "GrantM",
                                   "GrantMZero",
                                   "GrantS",
                                   "GrantM",
                                   "GrantAck",
                                   "GrantAck",
                                   "",
                                   "GrantData",
                                   "GrantAck"};
const char *const kProbeNames[] = {"ProbeRead", "ProbeInvalidate", "ProbeSnapshot", "CheckSC"};
const char *const kAnswerNames[] = {
    "no data", "data", "the absorbed Put", "wait_put", "SC valid", "SC invalid", "nothing yet"};
const char *const kAnswerWords[] = {
    "none", "data", "absorbed", "wait_put", "sc_valid", "sc_invalid", "later"};
const char *const kActNames[kActs] = {"load miss",
                                      "store miss",
                                      "zero",
                                      "store hit",
                                      "dirty eviction",
                                      "clean drop",
                                      "store push",
                                      "store write",
                                      "store request",
                                      "read prepared",
                                      "read finished",
                                      "LR hit",
                                      "LR miss",
                                      "SC",
                                      "SC fails locally",
                                      "D admitted",
                                      "decision hit",
                                      "decision miss",
                                      "slot refused",
                                      "retry blocked",
                                      "W sent",
                                      "W taken",
                                      "Put joins",
                                      "Put to lookup",
                                      "Put updates L2",
                                      "WA applied sent",
                                      "WA taken",
                                      "P sent",
                                      "P taken",
                                      "probe captured",
                                      "late absorb",
                                      "R sent",
                                      "R taken",
                                      "WA absorbed sent",
                                      "grant",
                                      "G taken",
                                      "grant installed",
                                      "C taken",
                                      "U sent",
                                      "U taken",
                                      "line detached",
                                      "line filled",
                                      "cbo done",
                                      "memory write",
                                      "write response",
                                      "other set takes a slot",
                                      "other set frees a slot",
                                      "stray response",
                                      "cbo",
                                      "line evicted",
                                      "DMA request"};

std::string Model::client_name(int c) const
{
    if (c == kAgent)
        return "management";
    if (c == kDma)
        return "DMA";
    if (c == kEvictor)
        return "a miss of another line";
    std::string name = "hart " + std::to_string(c / kEndpoints);
    if (cfg.endpoints > 1)
        name += c % kEndpoints ? " (second endpoint)" : " (first endpoint)";
    return name;
}

std::string Model::text(const Label &l) const
{
    const std::string hart = "hart " + std::to_string(l.a);
    const std::string sector = sector_name(l.b & 1);
    const std::string client = l.a < kClients ? client_name(l.a) : "";
    const std::string to = "hart " + std::to_string(l.b);
    switch (l.act) {
        case kActLoad:
            return hart + ": a load of " + sector + " misses and requests GetS";
        case kActStore:
            return hart + ": a store to " + sector + " requests GetM";
        case kActZero:
            return hart + ": cbo.zero requests GetMZero for the line";
        case kActStoreHit:
            return hart + ": a store writes its Modified copy of " + sector;
        case kActEvict:
            return hart + ": evicts dirty " + sector + " into a Put slot";
        case kActDrop:
            return hart + ": drops its copy of " + sector;
        case kActPush:
            return hart + ": pushes a store to " + sector;
        case kActPerform:
            return hart + ": writes its oldest store to " + sector;
        case kActAcquire:
            return hart + ": requests GetM for its store to " + sector;
        case kActPrepare:
            return hart + ": prepares a local read of X";
        case kActFinishRead:
            return hart + ": the prepared read returns its data";
        case kActLrHit:
            return hart + ": LR hits and samples " + sector;
        case kActLr:
            return hart + ": LR misses and requests " + sector;
        case kActSc:
            return hart + ": SC goes to the home";
        case kActScFails:
            return hart + ": SC fails, because its reservation is gone";
        case kActAdmit:
            return "home: admits the request of " + client;
        case kActHit:
            return "home: the request of " + client + " hits and starts its recall";
        case kActMiss:
            return "home: the request of " + client + " takes a fill" +
                   (l.b ? " and a write-back slot for line " + line_name(l.b - 1) : "");
        case kActRefused:
            return "home: refuses the request of " + client + ", no write-back slot";
        case kActBlocked:
            return "home: retries the request of " + client + ", another owner blocks it";
        case kActSendW:
            return hart + ": sends the Put of " + sector;
        case kActTakeW:
            return "home: takes the Put of " + sector + " from " + hart;
        case kActBind:
            return "home: joins the Put of " + sector + " from " + hart + " with the recall of " +
                   client_name(l.c);
        case kActToLookup:
            return "home: sends the Put of " + sector + " from " + hart + " to a tag lookup";
        case kActUpdate:
            return "home: writes the Put of " + sector + " from " + hart + " into L2";
        case kActSendWa:
            return "home: acknowledges the Put of " + sector + " from " + hart;
        case kActTakeWa:
            return hart + ": takes the acknowledgement for " + sector;
        case kActProbe:
            return "home: sends " + std::string(kProbeNames[l.c]) + " to " + to + " for " + client;
        case kActTakeP:
            return hart + ": receives " + kProbeNames[l.c] + " of " + sector;
        case kActCapture:
            return hart + ": captures " + kProbeNames[l.c] + " of " + sector;
        case kActAbsorbNow:
            return hart + ": takes the Put of " + sector + " back";
        case kActReply:
            return hart + ": answers for " + sector + " with " + kAnswerNames[l.c];
        case kActTakeR:
            return "home: takes the answer of " + hart + " for " + sector + ", " +
                   kAnswerNames[l.c];
        case kActAckAbsorbed:
            return "home: acknowledges the absorbed Put of " + to;
        case kActGrant:
            return "home: grants the request of " + client;
        case kActTakeG:
            return client + ": receives its grant";
        case kActInstall:
            return client + ": installs its grant and completes";
        case kActComplete:
            return "home: takes the completion of " + client;
        case kActRelease:
            return "home: releases the request of " + client;
        case kActTakeU:
            return client + ": receives its release";
        case kActDetach:
            return "home: the recall for " + client + " is complete, the line leaves its way";
        case kActFill:
            return "home: installs the line for " + client;
        case kActCboDone:
            return "home: completes the management request";
        case kActWrite:
            return "home: sends the write of line " + line_name(l.a);
        case kActWriteDone:
            return "memory: answers the write of line " + line_name(l.a);
        case kActOtherTake:
            return "another set: takes a write-back slot";
        case kActOtherDone:
            return "memory: answers another set's write";
        case kActStray:
            return "memory: a stray response names the slot of line " + line_name(l.a);
        case kActCbo:
            return std::string("management: requests ") + kOpNames[l.a] + " of the line";
        case kActEvictLine:
            return "home: a miss of another line evicts line X";
        case kActDma:
            return std::string("DMA: requests ") + kOpNames[l.a] + " of " + sector;
    }
    return "?";
}

// The packet or memory transfer at the home in this step, as README.md writes
// it, or nothing if the home cannot see the step.
std::string Model::packet(const State &before, const Label &l) const
{
    const auto word = [](auto... parts) {
        std::string all;
        ((all += (all.empty() ? "" : " ") + std::string(parts)), ...);
        return all;
    };
    const auto num = [](int v) { return std::to_string(v); };
    const auto who = [&](int c) {
        return c == kAgent ? std::string("cbo") : c == kDma ? std::string("dma") : num(hart_of(c));
    };
    const Request &r = before.request[l.a < kClients ? l.a : 0];
    const bool direct = request_stages() == 0;
    switch (l.act) {
        case kActLoad:
            return direct ? word("D", num(l.a), "GetS", num(l.b)) : "";
        case kActStore:
        case kActAcquire:
            return direct ? word("D", num(l.a), "GetM", num(l.b)) : "";
        case kActZero:
            return direct ? word("D", num(l.a), "GetMZero", "0") : "";
        case kActLr:
            return direct ? word("D", num(l.a), kOpNames[kLr], num(l.b)) : "";
        case kActSc:
            return direct ? word("D", num(l.a), kOpNames[kSc], num(l.b)) : "";
        case kActAdmit:
            return word("D", who(l.a), kOpNames[r.op], num(r.sector));
        case kActCbo:
            return word("D", "cbo", kOpNames[l.a], "0");
        case kActDma:
            return word("D", "dma", kOpNames[l.a], num(l.b));
        case kActSendW:
            return cfg.stages ? "" : word("W", num(l.a), num(l.b), num(l.c));
        case kActTakeW:
            return word("W", num(l.a), num(l.b), num(l.c));
        case kActSendWa:
            return word("WA", num(l.a), num(l.b), num(l.c), "applied");
        case kActAckAbsorbed:
            return word(
                "WA", num(l.b), num(round_sector(r)), num(r.absorb_id >> l.b & 1), "absorbed");
        case kActProbe:
            return word("P",
                        num(l.b),
                        num(round_sector(r)),
                        kProbeNames[l.c],
                        r.stage == kRecall ? "fill" : who(l.a));
        case kActReply:
        case kActTakeR: {
            if ((l.act == kActReply) != (cfg.stages == 0))
                return "";
            const std::string reply = word("R", num(l.a), num(l.b), kAnswerWords[l.c]);
            return l.c == kAbsorb || l.c == kWaitPut ? word(reply, num(before.hart[l.a].probe.slot))
                                                     : reply;
        }
        case kActGrant:
            return word("G", who(l.a), num(r.sector), r.failed ? "GrantFail" : kGrantNames[r.op]);
        case kActCboDone:
            return word("G", "cbo", "0", kGrantNames[r.op]);
        case kActComplete:
            return word("C", num(hart_of(l.a)), num(r.sector));
        case kActRelease:
            return word("U", num(hart_of(l.a)), num(r.sector));
        case kActFill:
            return word("FILL", num(line(r.sector)));
        case kActWrite:
            return word("WRITE", num(l.a));
        case kActWriteDone:
            return word("B", num(l.a));
        default:
            return "";
    }
}

std::string Model::describe(const State &s) const
{
    static const char *const stages[] = {"idle",
                                         "offered",
                                         "queued",
                                         "recalls",
                                         "writes",
                                         "in memory",
                                         "filled",
                                         "in service",
                                         "granting",
                                         "granted",
                                         "installed",
                                         "completed",
                                         "releasing"};
    static const char *const slots[] = {"idle", "not sent", "absorbed", "sent"};
    static const char *const boxes[] = {"", ", in its inbox", ", waits for a lookup", ", owed WA"};
    static const char *const probes[] = {
        "", "on the link", "arrived", "captured", "answered, R on the link"};
    static const char *const writes[] = {"free", "reserved", "holds", "sent"};
    std::ostringstream out;
    const auto harts = [](int mask) {
        return std::string(mask & 1 ? "0" : "") + (mask & 2 ? "1" : "");
    };
    for (int h = 0; h < kHarts; h++) {
        const Hart &hart = s.hart[h];
        out << "    hart " << h << ':';
        for (int i = 0; i < cfg.sectors; i++)
            out << ' ' << sector_name(i) << ' ' << "ISM"[hart.copy[i].perm];
        for (int k = 0; k < kSlots; k++) {
            const Slot &p = hart.put[k];
            if (p.state != kSlotIdle)
                out << "; Put " << k << " of " << sector_name(p.sector) << ' ' << slots[p.state]
                    << (p.w ? ", W on the link" : "") << boxes[p.box]
                    << (p.wa ? ", WA on the link" : "");
        }
        const Probe &p = hart.probe;
        if (p.state != kNoProbe)
            out << "; " << kProbeNames[p.op] << " of " << sector_name(p.sector) << " for "
                << client_name(p.by) << ' ' << probes[p.state];
        for (int i = 0; i < 2; i++)
            if (hart.store[i])
                out << "; " << (i ? "younger" : "oldest") << " store to "
                    << sector_name(hart.store[i] - 1);
        if (hart.lr != kNoLr)
            out << "; LR " << (hart.lr == kLrWaits ? "waits" : "sampled") << ", reservation "
                << (hart.reservation == kReservedSet ? "held" : "gone");
        out << '\n';
    }
    for (int c : clients_) {
        const Request &r = s.request[c];
        if (r.stage == kIdle)
            continue;
        out << "    " << client_name(c) << ": " << kOpNames[r.op] << ' ' << sector_name(r.sector)
            << ' ' << stages[r.stage];
        if (r.before)
            out << " behind " << __builtin_popcount(r.before);
        if (r.waiting)
            out << ", has the turn";
        if (recalling(r))
            out << ", probed [" << harts(r.sent) << "] answered [" << harts(r.seen)
                << "] waits for a Put of [" << harts(r.wait) << ']';
        out << '\n';
    }
    out << "    L2:";
    for (int i = 0; i < cfg.sectors; i++)
        out << ' ' << sector_name(i) << (s.resident >> line(i) & 1 ? " resident" : " absent");
    for (const Writeback &w : s.wb)
        if (w.state != kWbFree)
            out << "; a write-back slot " << writes[w.state] << ' '
                << (w.owner < kSectors ? "line " + line_name(w.owner) : "another set");
    out << '\n';
    return out.str();
}

// ---------------------------------------------------------------------------
// Breadth-first search
// ---------------------------------------------------------------------------

constexpr int kShards = 64;
constexpr int kLocalBits = 26;
constexpr u32 kNone = 0xffffffff;

u64 hash_words(const u64 *key, int words)
{
    u64 h = 0x9e3779b97f4a7c15ull;
    for (int i = 0; i < words; i++) {
        h ^= key[i];
        h *= 0xff51afd7ed558ccdull;
        h ^= h >> 32;
    }
    h *= 0xc4ceb9fe1a85ec53ull;
    return h ^ (h >> 29);
}

// The states whose hash selects this shard, in the order they were found.
struct Shard {
    std::vector<u64> keys;
    std::vector<u32> table; // local index + 1
    std::vector<u32> parent;
    std::vector<u16> depth;
    u32 count = 0;

    u32 insert(const u64 *key, int words, u64 hash, u32 from, int level, bool &found)
    {
        if (table.empty() || (u64(count) + 1) * 10 > table.size() * 7)
            grow(words);
        const std::size_t mask = table.size() - 1;
        std::size_t i = (hash >> 6) & mask;
        for (; table[i]; i = (i + 1) & mask)
            if (!std::memcmp(&keys[std::size_t(table[i] - 1) * words], key, words * sizeof(u64))) {
                found = true;
                return table[i] - 1;
            }
        found = false;
        table[i] = ++count;
        keys.insert(keys.end(), key, key + words);
        parent.push_back(from);
        depth.push_back(u16(level));
        return count - 1;
    }

  private:
    void grow(int words)
    {
        std::vector<u32> bigger(table.empty() ? 1024 : table.size() * 2);
        const std::size_t mask = bigger.size() - 1;
        for (u32 k = 0; k < count; k++) {
            std::size_t i = (hash_words(&keys[std::size_t(k) * words], words) >> 6) & mask;
            while (bigger[i])
                i = (i + 1) & mask;
            bigger[i] = k + 1;
        }
        table.swap(bigger);
    }
};

template <class F> void parallel(int threads, int jobs, F &&job)
{
    std::atomic<int> next{0};
    auto work = [&] {
        for (int i; (i = next++) < jobs;)
            job(i);
    };
    std::vector<std::thread> pool;
    for (int t = 1; t < std::min(threads, jobs); t++)
        pool.emplace_back(work);
    work();
    for (std::thread &t : pool)
        t.join();
}

struct Problem {
    int invariant = 0;
    std::string why;
    u32 state = kNone;     // the last state of the shortest run
    bool has_step = false; // the step from that state breaks the invariant
    Label step{};
};

class Search
{
  public:
    // only: check this invariant alone, 0 for all. A step that breaks another
    // one is then left out.
    Search(const Model &model, int threads, u64 limit, bool keep_edges, int only)
        : model_(model), words_(model.words()), threads_(threads), limit_(limit),
          keep_edges_(keep_edges), only_(only)
    {
    }

    Problem problem;
    bool limited = false;
    u64 states = 0, transitions = 0;
    int depth = 0;
    std::array<u64, kActs> taken{}; // transitions by kind

    // The transitions in the order of their sources, for the progress check.
    std::vector<u32> targets;
    std::vector<u16> labels; // fairness class, then mark << 6
    struct Range {
        u32 source;
        u32 count;
    };
    std::vector<Range> ranges;

    void run();

    State state(u32 id) const
    {
        State s;
        const Shard &shard = shards_[id >> kLocalBits];
        model_.unpack(&shard.keys[std::size_t(id & kLocalMask) * words_], s);
        return s;
    }
    u32 parent(u32 id) const { return shards_[id >> kLocalBits].parent[id & kLocalMask]; }
    int depth_of(u32 id) const { return shards_[id >> kLocalBits].depth[id & kLocalMask]; }
    u32 shard_size(int k) const { return shards_[k].count; }
    static u32 name(int shard, u32 local) { return u32(shard) << kLocalBits | local; }
    static constexpr u32 kLocalMask = (1u << kLocalBits) - 1;

    // The states of a shortest run from the initial state to this one.
    std::vector<u32> path(u32 id) const
    {
        std::vector<u32> run;
        for (; id != kNone; id = parent(id))
            run.push_back(id);
        std::reverse(run.begin(), run.end());
        return run;
    }
    // The label of a step between two stored states.
    Label label(u32 from, u32 to, int group = -1, int mark = -1) const
    {
        Label found{};
        bool done = false;
        const Shard &shard = shards_[to >> kLocalBits];
        const u64 *want = &shard.keys[std::size_t(to & kLocalMask) * words_];
        std::vector<u64> key(words_);
        model_.steps(state(from), [&](Next &n) {
            if (done || (group >= 0 && n.group != group) || (mark >= 0 && n.mark != mark))
                return;
            model_.canonical(n.s);
            model_.pack(n.s, key.data());
            if (!std::memcmp(key.data(), want, words_ * sizeof(u64))) {
                found = n.label;
                done = true;
            }
        });
        return found;
    }

  private:
    struct Chunk {
        std::array<std::vector<u64>, kShards> keys; // hash, then the packed state
        std::array<std::vector<u32>, kShards> parents;
        std::array<std::vector<u32>, kShards> ids;
        std::vector<u8> order;
        std::vector<u16> labels;
        std::vector<Range> ranges;
        u64 transitions = 0;
        std::array<u64, kActs> taken{};
        Problem problem;

        void clear()
        {
            for (int k = 0; k < kShards; k++) {
                keys[k].clear();
                parents[k].clear();
                ids[k].clear();
            }
            order.clear();
            labels.clear();
            ranges.clear();
            transitions = 0;
            taken.fill(0);
            problem = Problem{};
        }
    };

    void expand(u32 id, Chunk &out) const;

    const Model &model_;
    int words_, threads_;
    u64 limit_;
    bool keep_edges_;
    int only_;
    std::array<Shard, kShards> shards_;
};

void Search::expand(u32 id, Chunk &out) const
{
    const State s = state(id);
    const Shard &shard = shards_[id >> kLocalBits];
    const u64 *self = &shard.keys[std::size_t(id & kLocalMask) * words_];
    bool moves = false;
    u32 count = 0;
    std::array<u64, 1 + kWords> key;
    model_.steps(s, [&](Next &n) {
        if (out.problem.invariant)
            return;
        if (!n.broken) {
            const Verdict v = model_.check(n.s);
            n.broken = v.broken;
            n.why = v.why;
        }
        if (n.broken) {
            if (!only_ || n.broken == only_)
                out.problem = {n.broken, n.why, id, true, n.label};
            return;
        }
        model_.canonical(n.s);
        model_.pack(n.s, &key[1]);
        const bool same = !std::memcmp(&key[1], self, words_ * sizeof(u64));
        if (same && !n.group)
            return;
        moves |= n.group && !same;
        key[0] = hash_words(&key[1], words_);
        const int k = int(key[0] % kShards);
        out.keys[k].insert(out.keys[k].end(), key.begin(), key.begin() + 1 + words_);
        out.parents[k].push_back(id);
        out.transitions++;
        out.taken[n.label.act]++;
        if (keep_edges_) {
            out.order.push_back(u8(k));
            out.labels.push_back(u16(n.group | n.mark << 6));
            count++;
        }
    });
    if (keep_edges_)
        out.ranges.push_back({id, count});
    if (!out.problem.invariant && !moves && (!only_ || only_ == 11) &&
        (model_.pending(s) & ~Model::kLoops))
        out.problem = {11, "deadlock: work is pending and no agent can take a step", id, false, {}};
}

void Search::run()
{
    constexpr int kChunkStates = 512, kChunks = 256;
    std::array<u32, kShards> begin{}, end{};
    {
        State s = model_.initial();
        model_.canonical(s);
        std::vector<u64> key(words_);
        model_.pack(s, key.data());
        const u64 h = hash_words(key.data(), words_);
        bool found = false;
        shards_[h % kShards].insert(key.data(), words_, h, kNone, 0, found);
        end[h % kShards] = 1;
        states = 1;
    }
    std::vector<Chunk> chunks(kChunks);
    struct Piece {
        int shard;
        u32 from, to;
    };
    for (int level = 1; !problem.invariant; level++) {
        std::vector<Piece> pieces;
        for (int k = 0; k < kShards; k++)
            for (u32 i = begin[k]; i < end[k]; i += kChunkStates)
                pieces.push_back({k, i, std::min(end[k], i + kChunkStates)});
        if (pieces.empty())
            break;
        depth = level - 1;
        for (std::size_t base = 0; base < pieces.size() && !problem.invariant; base += kChunks) {
            const int n = int(std::min<std::size_t>(kChunks, pieces.size() - base));
            parallel(threads_, n, [&](int i) {
                Chunk &c = chunks[i];
                c.clear();
                const Piece &p = pieces[base + i];
                for (u32 k = p.from; k < p.to && !c.problem.invariant; k++)
                    expand(name(p.shard, k), c);
            });
            for (int i = 0; i < n && !problem.invariant; i++) {
                transitions += chunks[i].transitions;
                for (int k = 0; k < kActs; k++)
                    taken[k] += chunks[i].taken[k];
                problem = chunks[i].problem;
            }
            if (problem.invariant)
                break;
            // Each shard takes its new states in one fixed order, so the
            // result does not depend on the number of threads.
            parallel(threads_, kShards, [&](int k) {
                for (int i = 0; i < n; i++) {
                    Chunk &c = chunks[i];
                    const u64 *key = c.keys[k].data();
                    for (u32 from : c.parents[k]) {
                        bool found = false;
                        const u32 id =
                            shards_[k].insert(key + 1, words_, key[0], from, level, found);
                        if (keep_edges_)
                            c.ids[k].push_back(name(k, id));
                        key += 1 + words_;
                    }
                }
            });
            if (keep_edges_)
                for (int i = 0; i < n; i++) {
                    const Chunk &c = chunks[i];
                    std::array<std::size_t, kShards> at{};
                    for (u8 k : c.order)
                        targets.push_back(c.ids[k][at[k]++]);
                    labels.insert(labels.end(), c.labels.begin(), c.labels.end());
                    ranges.insert(ranges.end(), c.ranges.begin(), c.ranges.end());
                }
            states = 0;
            for (const Shard &shard : shards_)
                states += shard.count;
            if (states > limit_) {
                limited = true;
                return;
            }
        }
        for (int k = 0; k < kShards; k++) {
            begin[k] = end[k];
            end[k] = shards_[k].count;
        }
    }
}

// ---------------------------------------------------------------------------
// Progress
// ---------------------------------------------------------------------------

// For each obligation, look for a run in which it stays pending forever
// although every agent is served fairly. Such a run ends in a strongly
// connected set of states in which every weakly fair class that is enabled in
// all states, and every strongly fair class that is enabled in any, is taken.
class Progress
{
  public:
    Progress(const Model &model, const Search &search, int threads);

    // The stem and the cycle of a fair run that starves an obligation.
    struct Lasso {
        int obligation = -1;
        std::vector<u32> stem;
        struct Edge {
            u32 from, to;
            int group, mark;
        };
        std::vector<Edge> cycle;
    };
    bool run(Lasso &lasso);

  private:
    struct Edge {
        u32 to;
        u16 label;
        int group() const { return label & 63; }
        int mark() const { return label >> 6; }
    };
    u32 dense(u32 id) const { return base_[id >> kLocalBits] + (id & Search::kLocalMask); }
    template <class F> void edges(u32 v, F &&f) const
    {
        for (u64 e = first_[v]; e < first_[v] + count_[v]; e++)
            f(Edge{dense(search_.targets[e]), search_.labels[e]});
    }
    bool inside(int x, u32 tag, const Edge &e) const
    {
        const int mark = e.mark();
        if (x >= Model::kStoreWork && mark == kStoreDone0 + x - Model::kStoreWork)
            return false;
        return tag_[e.to] == tag;
    }
    // An SC failed although nobody wrote after its LR sampled.
    static bool is_denial(int x, int mark)
    {
        return x >= Model::kLoopWork && mark == kScDenied0 + x - Model::kLoopWork;
    }
    bool analyse(int x, std::vector<u32> &roots, u32 tag, Lasso &lasso);
    bool judge(int x, const std::vector<u32> &nodes, u32 tag, Lasso &lasso);
    void explain(int x, const std::vector<u32> &nodes, Lasso &lasso);
    bool tour(int x, u32 entry, std::size_t limit, std::vector<Lasso::Edge> &cycle);

    const Search &search_;
    std::array<u32, kShards + 1> base_{};
    std::vector<u32> id_;
    std::vector<u64> first_, enabled_;
    std::vector<u16> count_, pending_;
    std::vector<u32> tag_, index_, low_, seen_;
    u32 visit_ = 0;
    std::vector<std::vector<u32>> smaller_; // sets to look at again
    u32 next_tag_ = 0;
};

Progress::Progress(const Model &model, const Search &search, int threads) : search_(search)
{
    for (int k = 0; k < kShards; k++)
        base_[k + 1] = base_[k] + search.shard_size(k);
    const u32 n = base_[kShards];
    id_.resize(n);
    first_.resize(n);
    count_.resize(n);
    enabled_.resize(n);
    pending_.resize(n);
    tag_.resize(n);
    index_.resize(n);
    low_.resize(n);
    u64 at = 0;
    for (const Search::Range &r : search.ranges) {
        const u32 v = dense(r.source);
        id_[v] = r.source;
        first_[v] = at;
        count_[v] = u16(r.count);
        at += r.count;
    }
    const int jobs = int(n / 4096 + 1);
    parallel(threads, jobs, [&](int job) {
        for (u32 v = u32(job) * 4096; v < std::min(n, (u32(job) + 1) * 4096); v++) {
            pending_[v] = u16(model.pending(search.state(id_[v])));
            u64 mask = 0;
            edges(v, [&](const Edge &e) { mask |= 1ull << e.group(); });
            enabled_[v] = mask & ~1ull;
        }
    });
}

bool Progress::run(Lasso &lasso)
{
    const u32 n = u32(id_.size());
    for (int x = 0; x < Model::kObligations; x++) {
        std::vector<u32> roots;
        const u32 tag = ++next_tag_;
        for (u32 v = 0; v < n; v++)
            if (pending_[v] >> x & 1) {
                tag_[v] = tag;
                roots.push_back(v);
            }
        if (roots.empty())
            continue;
        if (analyse(x, roots, tag, lasso))
            return true;
        while (!smaller_.empty()) {
            std::vector<u32> nodes = std::move(smaller_.back());
            smaller_.pop_back();
            const u32 smaller = ++next_tag_;
            for (u32 v : nodes)
                tag_[v] = smaller;
            if (analyse(x, nodes, smaller, lasso))
                return true;
        }
        std::fill(tag_.begin(), tag_.end(), 0);
    }
    return false;
}

// Tarjan's algorithm on the states with this tag.
bool Progress::analyse(int x, std::vector<u32> &roots, u32 tag, Lasso &lasso)
{
    for (u32 v : roots)
        index_[v] = 0;
    struct Frame {
        u32 v;
        u32 edge;
    };
    std::vector<Frame> calls;
    std::vector<u32> stack, nodes;
    u32 counter = 0;
    constexpr u32 kClosed = 0xffffffff;
    for (u32 root : roots) {
        if (index_[root])
            continue;
        index_[root] = low_[root] = ++counter;
        stack.push_back(root);
        calls.push_back({root, 0});
        while (!calls.empty()) {
            Frame &frame = calls.back();
            const u32 v = frame.v;
            if (frame.edge < count_[v]) {
                const u64 at = first_[v] + frame.edge++;
                const Edge e{dense(search_.targets[at]), search_.labels[at]};
                if (!inside(x, tag, e))
                    continue;
                if (!index_[e.to]) {
                    index_[e.to] = low_[e.to] = ++counter;
                    stack.push_back(e.to);
                    calls.push_back({e.to, 0});
                } else if (low_[e.to] != kClosed)
                    low_[v] = std::min(low_[v], index_[e.to]);
                continue;
            }
            calls.pop_back();
            if (!calls.empty())
                low_[calls.back().v] = std::min(low_[calls.back().v], low_[v]);
            if (low_[v] != index_[v])
                continue;
            nodes.clear();
            u32 w;
            do {
                w = stack.back();
                stack.pop_back();
                low_[w] = kClosed;
                nodes.push_back(w);
            } while (w != v);
            if (judge(x, nodes, tag, lasso))
                return true;
        }
    }
    return false;
}

bool Progress::judge(int x, const std::vector<u32> &nodes, u32 tag, Lasso &lasso)
{
    // Give the component its own tag, so that its inner edges can be told.
    const u32 own = ++next_tag_;
    for (u32 v : nodes)
        tag_[v] = own;
    u64 always = ~0ull, ever = 0, taken = 0;
    bool cyclic = false, denied = false;
    for (u32 v : nodes) {
        always &= enabled_[v];
        ever |= enabled_[v];
        edges(v, [&](const Edge &e) {
            if (!inside(x, own, e))
                return;
            cyclic = true;
            taken |= 1ull << e.group();
            denied |= is_denial(x, e.mark());
        });
    }
    auto restore = [&] {
        for (u32 v : nodes)
            tag_[v] = tag;
        return false;
    };
    if (!cyclic || (x >= Model::kLoopWork && !denied) || (always & ~Model::kStrong & ~taken))
        return restore();
    const u64 missed = ever & Model::kStrong & ~taken;
    if (!missed) {
        explain(x, nodes, lasso);
        return true;
    }
    std::vector<u32> rest;
    for (u32 v : nodes)
        if (!(enabled_[v] & missed))
            rest.push_back(v);
    if (!rest.empty())
        smaller_.push_back(std::move(rest));
    return restore();
}

// A run into the component and a cycle through it that serves every class as
// fairness demands. The run to each entry is shortest. The cycle is built
// greedily, and the best of the entries nearest to the initial state is kept.
void Progress::explain(int x, const std::vector<u32> &nodes, Lasso &lasso)
{
    constexpr std::size_t kEntries = 2000;
    std::vector<u32> entries = nodes;
    const auto key = [&](u32 v) { return std::make_pair(search_.depth_of(id_[v]), id_[v]); };
    const auto nearer = [&](u32 a, u32 b) { return key(a) < key(b); };
    const std::size_t count = std::min(kEntries, entries.size());
    std::partial_sort(entries.begin(), entries.begin() + count, entries.end(), nearer);
    entries.resize(count);
    seen_.assign(id_.size(), 0);
    visit_ = 0;
    lasso.obligation = x;
    std::size_t best = ~std::size_t(0);
    for (u32 entry : entries) {
        const std::size_t stem = search_.depth_of(id_[entry]);
        std::vector<Lasso::Edge> cycle;
        if (stem < best && tour(x, entry, best - stem, cycle)) {
            best = stem + cycle.size();
            lasso.stem = search_.path(id_[entry]);
            lasso.cycle = std::move(cycle);
        }
    }
}

// One such cycle from entry, shorter than limit.
bool Progress::tour(int x, u32 entry, std::size_t limit, std::vector<Lasso::Edge> &cycle)
{
    const u32 own = tag_[entry];
    u64 always = enabled_[entry], ever = enabled_[entry], taken = 0;
    bool denied = x < Model::kLoopWork;
    u32 here = entry;
    struct Visit {
        u32 v, from;
        u16 label;
    };
    std::vector<Visit> queue;
    // Extend the cycle by a shortest path to a step that helps.
    auto extend = [&](auto &&helps) {
        visit_++;
        queue.assign(1, {here, kNone, 0});
        seen_[here] = visit_;
        for (std::size_t at = 0; at < queue.size(); at++) {
            bool done = false;
            edges(queue[at].v, [&](const Edge &e) {
                if (done || !inside(x, own, e))
                    return;
                done = helps(e);
                if (!done && seen_[e.to] == visit_)
                    return;
                seen_[e.to] = visit_;
                queue.push_back({e.to, u32(at), e.label});
            });
            if (!done)
                continue;
            const std::size_t from = cycle.size();
            for (u32 k = u32(queue.size()) - 1; k; k = queue[k].from) {
                const Edge e{queue[k].v, queue[k].label};
                cycle.push_back({id_[queue[queue[k].from].v], id_[e.to], e.group(), e.mark()});
                taken |= 1ull << e.group();
                always &= enabled_[e.to];
                ever |= enabled_[e.to];
                denied |= is_denial(x, e.mark());
            }
            std::reverse(cycle.begin() + from, cycle.end());
            here = queue.back().v;
            return true;
        }
        return false;
    };
    while (cycle.size() < limit) {
        const u64 weak = always & ~Model::kStrong & ~taken & ~1ull;
        const u64 strong = ever & Model::kStrong & ~taken;
        bool found = true;
        if (!denied)
            found = extend([&](const Edge &e) { return is_denial(x, e.mark()); });
        else if (weak | strong)
            found = extend([&](const Edge &e) {
                return ((weak | strong) >> e.group() & 1) || (weak & ~enabled_[e.to]);
            });
        else if (here != entry || cycle.empty())
            found = extend([&](const Edge &e) { return e.to == entry; });
        else
            return true;
        if (!found)
            return false;
    }
    return false;
}

// ---------------------------------------------------------------------------
// Packet logs
// ---------------------------------------------------------------------------

// Follows a log of the packets at the home. It keeps every model state that
// the log allows, because steps that the home cannot see may happen between
// two packets. Packets of one cycle may be taken in any order.
class Replay
{
  public:
    explicit Replay(const Model &model) : model_(model)
    {
        for (bool cold : {true, false}) {
            State s = model.initial(cold);
            add(states_, s);
        }
    }

    // Take the packets of one cycle. False if the model allows none of them
    // in some order; allowed() then tells what it would have taken.
    bool take(const std::vector<std::string> &packets)
    {
        const unsigned all = (1u << packets.size()) - 1;
        std::vector<Set> reached(all + 1);
        reached[0] = std::move(states_);
        allowed_.clear();
        for (unsigned mask = 0; mask < all; mask++) {
            follow(reached[mask], [&](const std::string &packet, const State &after) {
                bool wanted = false;
                for (std::size_t i = 0; i < packets.size(); i++)
                    if (!(mask >> i & 1) && matches(packet, packets[i])) {
                        State next = after;
                        add(reached[mask | 1u << i], next);
                        wanted = true;
                    }
                if (!wanted)
                    allowed_.push_back(packet);
            });
        }
        peak_ = std::max(peak_, reached[0].size());
        states_ = std::move(reached[all]);
        return !states_.empty();
    }
    std::vector<std::string> allowed()
    {
        std::sort(allowed_.begin(), allowed_.end());
        allowed_.erase(std::unique(allowed_.begin(), allowed_.end()), allowed_.end());
        return allowed_;
    }
    std::size_t peak() const { return peak_; }

  private:
    using Key = std::array<u64, kWords>;
    struct Hash {
        std::size_t operator()(const Key &key) const { return hash_words(key.data(), kWords); }
    };
    using Set = std::unordered_set<Key, Hash>;

    bool add(Set &set, State &s) const
    {
        model_.canonical(s);
        Key key{};
        model_.pack(s, key.data());
        return set.insert(key).second;
    }
    // A log may leave out the last words of a packet.
    static bool matches(const std::string &packet, const std::string &logged)
    {
        return !packet.compare(0, logged.size(), logged) &&
               (packet.size() == logged.size() || packet[logged.size()] == ' ');
    }
    // Add what the hidden steps reach, and pass on every visible step. END is
    // allowed when nothing is outstanding.
    template <class F> void follow(Set &set, F &&visible) const
    {
        std::vector<Key> work(set.begin(), set.end());
        while (!work.empty()) {
            const Key key = work.back();
            work.pop_back();
            State s;
            model_.unpack(key.data(), s);
            if (model_.quiet(s))
                visible("END", s);
            model_.steps(s, [&](Next &n) {
                // A step that breaks an invariant leads to no state, as in the
                // search.
                if (n.broken || model_.check(n.s).broken)
                    return;
                const std::string packet = model_.packet(s, n.label);
                if (!packet.empty()) {
                    visible(packet, n.s);
                    return;
                }
                State next = n.s;
                if (add(set, next)) {
                    Key more{};
                    model_.pack(next, more.data());
                    work.push_back(more);
                }
            });
        }
    }

    const Model &model_;
    Set states_;
    std::vector<std::string> allowed_;
    std::size_t peak_ = 0;
};

// Read "cycle packet" lines. Successive lines of one cycle belong together.
int replay(const Config &config, std::istream &in)
{
    const Model model(config, 0);
    Replay run(model);
    std::vector<std::string> packets;
    std::string cycle, line_text;
    u64 count = 0;
    int first = 1;
    const auto take = [&](int next) {
        if (packets.size() > 12) {
            std::cout << "line " << first << ": more than 12 packets in cycle " << cycle << '\n';
            return false;
        }
        if (!packets.empty() && !run.take(packets)) {
            std::cout << "line " << first << ": cycle " << cycle << ": the model does not allow";
            for (std::size_t i = 0; i < packets.size(); i++)
                std::cout << (i ? ", " : " ") << packets[i];
            std::cout << "\nallowed there:\n";
            for (const std::string &packet : run.allowed())
                std::cout << "  " << packet << '\n';
            return false;
        }
        count += packets.size();
        packets.clear();
        first = next;
        return true;
    };
    int number = 0;
    while (std::getline(in, line_text)) {
        number++;
        const std::size_t space = line_text.find(' ');
        if (space == std::string::npos) {
            std::cout << "line " << number << ": expected a cycle and a packet\n";
            return 2;
        }
        if (line_text.substr(0, space) != cycle && !take(number))
            return 1;
        cycle = line_text.substr(0, space);
        packets.push_back(line_text.substr(space + 1));
    }
    if (!take(number + 1))
        return 1;
    std::cout << count << " packets are allowed, at most " << run.peak() << " states at once\n";
    return 0;
}

// Print the packets of a pseudo-random run: some free steps, then only steps
// that finish what was started.
void walk(const Config &config, u64 seed, int length)
{
    const Model model(config, 0);
    State s = model.initial();
    u64 random = seed * 0x9e3779b97f4a7c15ull + 1;
    int cycle = 0;
    for (int i = 0; i < length || !model.quiet(s); i++) {
        std::vector<Next> choices;
        model.steps(s, [&](Next &n) {
            if (!n.broken && (n.group || i < length))
                choices.push_back(n);
        });
        random ^= random << 13;
        random ^= random >> 7;
        random ^= random << 17;
        const Next &n = choices[(random >> 16) % choices.size()];
        const std::string packet = model.packet(s, n.label);
        cycle += !packet.empty();
        if (n.label.act == kActRelease && !config.replay)
            std::cout << cycle << " C" << packet.substr(1) << '\n'; // one step
        if (!packet.empty())
            std::cout << cycle << ' ' << packet << '\n';
        s = n.s;
    }
    std::cout << ++cycle << " END\n";
}

// ---------------------------------------------------------------------------
// Configurations and the command line
// ---------------------------------------------------------------------------

std::vector<Config> configurations()
{
    std::vector<Config> all(9);
    Config &c1 = all[0], &c2 = all[1], &c3 = all[2], &c4 = all[3], &c5 = all[4], &c6 = all[5];
    Config &c2x = all[6], &c5x = all[7], &line = all[8];
    c1.name = "c1";
    c1.about = "one sector, one buffered store and one prepared read per hart";
    c1.buffer = 1;
    c1.overlap = true;

    c2.name = "c2";
    c2.about = "both sectors of one line, GetMZero, cbo.clean and cbo.flush";
    c2.sectors = 2;
    c2.same_line = true;
    c2.zero = c2.cbo = true;

    c2x = c2;
    c2x.name = "c2x";
    c2x.about = "c2 with evictions of the line by misses of other lines";
    c2x.evict = true;

    c3.name = "c3";
    c3.about = "two lines that share one way, four write-back slots shared with other sets";
    c3.sectors = 2;
    c3.one_way = true;
    c3.traffic = true;

    c4 = c3;
    c4.name = "c4";
    c4.about = "c3 with DMA reads and writes, one fill and one engine";
    c4.dma = true;
    c4.fills = c4.engines = 1;

    c5.name = "c5";
    c5.about = "two buffered stores and two endpoints per hart, two lines";
    c5.sectors = 2;
    c5.endpoints = 2;
    c5.buffer = 2;
    c5.loads = false;

    c5x = c5;
    c5x.name = "c5x";
    c5x.about = "c5 with loads";
    c5x.loads = true;

    c6.name = "c6";
    c6.about = "one sector, LR/SC loops against loads and stores";
    c6.reserve = true;

    line = c2x;
    line.name = "line";
    line.about = "every kind of request to one line, for packet logs";
    line.endpoints = 2;
    line.stages = 2;
    line.pooled = line.dma = line.reserve = line.replay = true;
    return all;
}

struct RuleName {
    std::string name;
    u32 rules;
    const char *about; // the reversed rule
};

const RuleName kRules[] = {
    {"overlap-read", kOverlapRead, "a store push leaves a prepared read valid"},
    {"put-line-scope", kPutScope, "GetMZero and cbo compare Puts by 32-byte sector"},
    {"put-pair-scope", kPutPairByLine, "two Puts compare by 64-byte line"},
    {"admit-source", kAdmitSource, "the completion table accepts hart 0 only"},
    {"credited-put", kPutWaits, "a Put waits while a matching demand is in service"},
    {"probe-decides-once", kProbeAbsorb, "a probe waits until it can take a frozen Put back"},
    {"put-receipt", kPutForgotten, "the home forgets an applied Put when it acknowledges it"},
    {"no-borrow", kStoreBorrow, "a younger store may own its line before the oldest store"},
    {"wb-turn", kWbTurn, "a refused request gets no turn for the next write-back slot"},
    {"turn-kept", kTurnLost, "a refused request loses its turn when another owner blocks it"},
    {"wb-response", kWbResponse, "a response frees a write-back slot by its ID alone"},
    {"probe-every-hart",
     kProbeOneHart | kForwardMiss,
     "the home probes hart 0 only and forwards a missing line without a probe"},
    {"probe-peer", kProbeOneHart, "the home probes hart 0 only"},
    {"replay-miss", kForwardMiss, "the home forwards a missing line without a probe"},
    {"fill-hold", kFillMoves, "a filled line can lose its way before its request is decided"},
    {"lr-sample", kLrSample, "an invalidation fails an LR that has not sampled"},
    {"lr-cut", kLrKept, "an invalidation leaves a sampled LR's reservation valid"},
    {"lr-read-probe", kLrReadProbe, "a read probe ends a reservation"},
    {"cut-on-miss", kCutOnHit, "an invalidation that misses does not cut the load queue"},
    {"every-reply", kSkipReply, "a recall with data does not wait for its last reply"},
    {"victim-every-hart", kVictimReadOne, "an L2 eviction recalls hart 0 only"},
    {"slot-until-ack", kSlotAtSend, "an L1D reuses a Put slot as soon as W is sent"},
    {"link-wins", kAbsorbOnLink, "a probe absorbs a Put that is on the link"},
    {"ack-before-probe", kProbePassesAck, "a probe may pass an earlier acknowledgement"},
    {"probe-owns-l1d", kProbeShares, "an L1D works on between a probe's capture and its reply"},
    {"slot-fence", kNoFence, "a Put slot is reused while a wait_put reply names it"},
};

// What each reversed rule breaks, and where. only: see Search. An invariant of
// 0 says that every invariant still holds.
struct Control {
    const char *rule, *config;
    int stages, only, invariant;
};

const Control kControls[] = {
    {"overlap-read", "c1", 0, 0, 2},    {"put-line-scope", "c2", 0, 0, 11},
    {"put-pair-scope", "c2", 0, 0, 11}, {"admit-source", "c1", 0, 0, 11},
    {"credited-put", "c1", 0, 0, 11},   {"probe-decides-once", "c1", 0, 0, 11},
    {"put-receipt", "c1", 0, 0, 11},    {"no-borrow", "c5", 0, 0, 11},
    {"wb-turn", "c3", 0, 0, 11},        {"turn-kept", "c3", 0, 0, 11},
    {"wb-response", "c3", 0, 0, 7},     {"probe-every-hart", "c1", 0, 0, 2},
    {"probe-peer", "c1", 0, 0, 2},      {"replay-miss", "c3", 0, 0, 1},
    {"fill-hold", "c3", 0, 0, 11},      {"lr-sample", "c6", 0, 0, 11},
    {"lr-cut", "c6", 0, 0, 8},          {"lr-read-probe", "c6", 0, 0, 11},
    {"cut-on-miss", "c1", 0, 0, 10},    {"every-reply", "c1", 0, 0, 6},
    {"every-reply", "c1", 0, 5, 5},     {"victim-every-hart", "c3", 0, 0, 9},
    {"slot-until-ack", "c1", 0, 0, 2},  {"slot-until-ack", "c3", 0, 4, 4},
    {"link-wins", "c1", 1, 0, 3},       {"ack-before-probe", "c1", 1, 0, 11},
    {"probe-owns-l1d", "c4", 0, 0, 3},  {"slot-fence", "c1", 1, 0, 0},
};

const char *const kInvariants[] = {
    "",
    "one writer or any number of readers",
    "the newest version is held and is the one granted",
    "each Put is absorbed or applied once and gets one WA",
    "an arriving Put finds its inbox free",
    "done, seen, sent and need are nested",
    "nothing completes while a reply, a Put or a WA is owed",
    "a write-back slot is freed only by its own response",
    "an SC succeeds only if nobody wrote after the LR sampled",
    "a line absent from L2 is not Modified in an L1D",
    "every invalidation reaches the load queues",
    "every fairly served request finishes",
};

void print_steps(const Model &model, const Search &search, const std::vector<u32> &run, bool dump)
{
    for (std::size_t i = 1; i < run.size(); i++) {
        std::cout << "  " << i << ". " << model.text(search.label(run[i - 1], run[i])) << '\n';
        if (dump)
            std::cout << model.describe(search.state(run[i]));
    }
}

void print_lasso(const Model &model, const Search &search, const Progress::Lasso &lasso, bool dump)
{
    print_steps(model, search, lasso.stem, dump);
    std::cout << "  then for ever:\n";
    std::size_t i = lasso.stem.size();
    for (const Progress::Lasso::Edge &e : lasso.cycle)
        std::cout << "  " << i++ << ". " << model.text(search.label(e.from, e.to, e.group, e.mark))
                  << '\n';
    const int x = lasso.obligation;
    const auto hart = [](int h) { return " of hart " + std::to_string(h); };
    std::cout << "  => "
              << (x < Model::kPutWork     ? "the request of " + model.client_name(x)
                  : x < Model::kStoreWork ? "a Put" + hart((x - Model::kPutWork) / 2)
                  : x < Model::kLoopWork  ? "a store" + hart(x - Model::kStoreWork)
                                          : "an LR/SC loop" + hart(x - Model::kLoopWork))
              << " never finishes, although every agent is served\n";
}

struct Options {
    int threads = 1;
    u64 limit = 3000000000ull;
    bool progress = true;
    bool dump = false;
    bool coverage = false;
    bool trace = true;
    int only = 0;
};

struct Outcome {
    int code = 0;      // 0: the invariants hold, 1: one fails, 3: the state limit
    int invariant = 0; // the one that fails
};

Outcome explore(const Config &config, u32 reversed, const Options &options)
{
    const auto start = std::chrono::steady_clock::now();
    const Model model(config, reversed);
    const bool progress = options.progress && (!options.only || options.only == 11);
    Search search(model, options.threads, options.limit, progress, options.only);
    search.run();
    const std::string title = config.name + " S=" + std::to_string(config.stages) + ": ";
    std::cout << title << search.states << " states, " << search.transitions
              << " transitions, depth " << search.depth << '\n';
    if (options.coverage)
        for (int k = 0; k < kActs; k++)
            std::cout << "  " << kActNames[k] << ": " << search.taken[k] << '\n';
    Outcome outcome;
    const Problem &p = search.problem;
    if (search.limited) {
        std::cout << title << "stopped at the state limit\n";
        outcome.code = 3;
    } else if (p.invariant) {
        const std::vector<u32> run = search.path(p.state);
        std::cout << title << "invariant " << p.invariant << " fails (" << kInvariants[p.invariant]
                  << "), " << run.size() - 1 + p.has_step << " steps\n";
        if (options.trace) {
            print_steps(model, search, run, options.dump);
            if (p.has_step)
                std::cout << "  " << run.size() << ". " << model.text(p.step) << '\n';
            std::cout << "  => " << p.why << '\n';
            if (!p.has_step)
                std::cout << model.describe(search.state(p.state));
        }
        outcome = {1, p.invariant};
    } else if (progress) {
        Progress::Lasso lasso;
        if (Progress(model, search, options.threads).run(lasso)) {
            std::cout << title << "invariant 11 fails (" << kInvariants[11] << "), "
                      << lasso.stem.size() - 1 << " steps, then a cycle of " << lasso.cycle.size()
                      << '\n';
            if (options.trace)
                print_lasso(model, search, lasso, options.dump);
            outcome = {1, 11};
        } else
            std::cout << title
                      << (options.only ? "invariant 11 holds\n" : "invariants 1 to 11 hold\n");
    } else if (options.only)
        std::cout << title << "invariant " << options.only << " holds\n";
    else
        std::cout << title << "invariants 1 to 10 hold, no deadlock\n";
    std::cout << std::flush;
    const std::chrono::duration<double> seconds = std::chrono::steady_clock::now() - start;
    std::cerr << title << seconds.count() << " s\n";
    return outcome;
}

void usage()
{
    std::cerr << "usage: home_model --config NAME [--stages N]... [--reverse RULE]\n"
                 "                  [--only INVARIANT] [--no-progress] [--coverage] [--dump]\n"
                 "                  [--threads N] [--limit STATES]\n"
                 "       home_model --controls [--threads N]\n"
                 "       home_model --config NAME [--stages N] --walk STEPS [--seed N]\n"
                 "       home_model --replay < LOG\n"
                 "configurations:\n";
    for (const Config &c : configurations())
        std::cerr << "  " << c.name << ": " << c.about << '\n';
    std::cerr << "rules, and what reversing each one does:\n";
    for (const RuleName &r : kRules)
        std::cerr << "  " << r.name << ": " << r.about << '\n';
    std::exit(2);
}

template <class Range> auto find_named(const Range &range, const std::string &name)
{
    const auto found = std::find_if(
        std::begin(range), std::end(range), [&](const auto &item) { return item.name == name; });
    if (found == std::end(range))
        usage();
    return found;
}

// Reverse one rule at a time. Each control must break the invariant that the
// table names, and no other one first.
int controls(const Options &given)
{
    int wrong = 0;
    const std::vector<Config> all = configurations();
    for (const Control &c : kControls) {
        Config config = *find_named(all, c.config);
        config.stages = c.stages;
        Options options = given;
        options.trace = false;
        options.only = c.only;
        std::cout << c.rule << (c.only ? " (invariant " + std::to_string(c.only) + " only)" : "")
                  << '\n';
        const Outcome outcome = explore(config, find_named(kRules, c.rule)->rules, options);
        if (outcome.code != (c.invariant != 0) || outcome.invariant != c.invariant) {
            std::cout << "expected "
                      << (c.invariant ? "invariant " + std::to_string(c.invariant)
                                      : std::string("every invariant to hold"))
                      << '\n';
            wrong++;
        }
    }
    std::cout << std::size(kControls) - wrong << " of " << std::size(kControls)
              << " controls give the expected result\n";
    return wrong != 0;
}

int run(int argc, char **argv)
{
    const std::vector<Config> all = configurations();
    std::vector<Config> chosen;
    std::vector<int> stages;
    u32 reversed = 0;
    int steps = 0;
    u64 seed = 1;
    bool every_control = false;
    Options options;
    for (int i = 1; i < argc; i++) {
        const std::string arg = argv[i];
        const auto value = [&]() -> std::string { return ++i < argc ? argv[i] : (usage(), ""); };
        const auto number = [&] {
            const std::string digits = value();
            if (digits.empty() || digits.size() > 12 ||
                digits.find_first_not_of("0123456789") != std::string::npos)
                usage();
            return std::stoull(digits);
        };
        if (arg == "--config")
            chosen.push_back(*find_named(all, value()));
        else if (arg == "--stages")
            stages.push_back(int(number()));
        else if (arg == "--reverse")
            reversed |= find_named(kRules, value())->rules;
        else if (arg == "--controls")
            every_control = true;
        else if (arg == "--only")
            options.only = int(number());
        else if (arg == "--no-progress")
            options.progress = false;
        else if (arg == "--coverage")
            options.coverage = true;
        else if (arg == "--dump")
            options.dump = true;
        else if (arg == "--threads")
            options.threads = int(number());
        else if (arg == "--limit")
            options.limit = number();
        else if (arg == "--walk")
            steps = int(number());
        else if (arg == "--seed")
            seed = number();
        else if (arg == "--replay")
            return replay(*find_named(all, "line"), std::cin);
        else
            usage();
    }
    if (options.only > 11 || (options.only == 11 && !options.progress))
        usage(); // nothing would be checked
    if (every_control)
        return controls(options);
    if (chosen.empty())
        usage();
    int result = 0;
    for (const Config &c : chosen)
        for (int s : stages.empty() ? std::vector<int>{c.stages} : stages) {
            Config config = c;
            config.stages = s;
            if (steps)
                walk(config, seed, steps);
            else
                result = std::max(result, explore(config, reversed, options).code);
        }
    return result;
}

} // namespace

int main(int argc, char **argv)
{
    return run(argc, argv);
}
