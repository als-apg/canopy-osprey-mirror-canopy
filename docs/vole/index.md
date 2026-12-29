# Vole data buffer

Vole is an in-memory time-series data buffer that sits between Hare (live PV data broker) and the Formula Engine (formula evaluator). It maintains per-PV ring buffers that combine live data from Hare with historical data seeded from Mole, providing Formula Engine with a unified, low-latency data layer for formula evaluation.

## How it works

Each PV gets its own **ring buffer** — a fixed-capacity FIFO queue of timestamped samples. When the buffer is full, the oldest samples are dropped to make room for new ones.

```mermaid
graph LR
    Mole["Mole (archiver)"] -->|seed| Ring["Per-PV Ring\n(FIFO, bounded)"]
    Hare["Hare (live broker)"] -->|append| Ring
    Ring -->|read| FormulaEngine["Formula Engine (evaluator)"]
```

Key properties:

- **Per-PV capacity**: Each ring holds up to `max_points` samples (default: 500,000)
- **Global memory ceiling**: Total memory across all rings is bounded (default: 4 GB)
- **LRU eviction**: When the global ceiling is reached, entire rings are evicted starting with the least-recently-accessed PV
- **~80 bytes per sample**: Memory estimation for capacity planning

## Auto-provisioning

When the Formula Engine evaluates a formula referencing a PV that Vole doesn't have buffered, Vole automatically provisions it:

1. **Subscribe** — Registers with Hare for live updates so future samples arrive automatically
2. **Seed** — Fetches historical data from Mole for the requested time window and loads it into the PV's ring buffer. What arrives live meanwhile is kept
3. **Serve** — The PV is now available for all subsequent formula evaluations

This happens transparently on first access. A later evaluation is answered from the in-memory buffer as far as the buffer holds its period. The rest is read from Mole:

- **A period in the past** is read for that evaluation only. The buffer does not keep it, so it takes no memory from other PVs.
- **A period that ends now** is kept in the buffer, so a live formula reads Mole once and not on every update. If the first live value arrives after that read, the time between the two is read as well, once, a minute after the first read. Until then the curve lacks it. If the IOC's clock is more than a minute ahead, that time is read once a minute until the server's clock has caught up.

A live formula (`t1Ns` = 0) reaches back no further than the PV's ring does (`max_points` samples). A request with a fixed end is answered for its whole period.

A period "ends now" when it ends less than 60 s before the server's time. A client whose clock is further behind asks for periods in the past, so Mole is read for each of its requests.

### What the answer says when something is missing

- **Mole cannot be read** — the evaluation fails with `archiver_unavailable` (503), also when the buffer holds a part of the period. A period in the past is read again on the next request. For a period that ends now Mole is asked again after 60 s, or as soon as another read of the PV succeeds. If the archive refuses the request, for example because the period has too many samples, the evaluation fails with the status and code of that refusal: a shorter period may work. A PV that is not archived is no failure: its live samples are all there is.
- **The PV's connection was lost** — the buffer does not count the outage as complete. The next evaluation over it reads that part from Mole, a live formula once. While the connection is still down, a period that ends now is read about once a minute, so its end can be up to two minutes old.
- **Mole receives samples late** — what reaches Mole after a formula has read that time is missing from the live formula, and from periods that end less than a minute ago. Periods that end earlier have it.
- **There is no room for the PV's history** — the memory limit dropped its buffer. The evaluation fails with `pv_not_buffered` (404), and Vole tries again after 60 s.
- **The PV did not change in the period** — the value that holds at `t0Ns` is the last one before it, from the buffer or from Mole. If every input has one, the result begins with a point at `t0Ns`. If Mole has no earlier value, the curve begins at the first sample. It also does when `t0Ns` lies in an outage that has not been read.
- **The PV's time stamp was never set** — a record that was not processed since its IOC started, for example after a restart, reports its value with a stamp of 1990. Vole stores such a value at the time it received it. Scalar and table formulas then show that time too. For the time before, Mole is read: up to the receipt a curve shows Mole's last value, also when the IOC restarted earlier. If the PV is not archived, its value before the receipt is unknown, so older table rows have none.

## Data lifecycle

### Live vs. archive samples

Every sample in Vole is tagged with its source:

- **`live`** — Received from Hare in real-time
- **`archive`** — Seeded from Mole historical data

When both sources provide a sample at the same timestamp, the live sample wins.

### Ordering rules

Vole enforces strict time ordering within each ring:

- Samples must arrive in monotonically increasing timestamp order
- Out-of-order samples are rejected (not added to the buffer)
- A live sample with a stamp from before 1991 gets the time it was received as its stamp. If the next sample has a real stamp that is older, it replaces that one
- Archive samples with timestamps at or after the earliest live sample are skipped during seeding

This guarantees that the ring's contents are always sorted, enabling efficient time-window queries.

### Buffer lifecycle

- **Created** on first access (via auto-provisioning, explicit seed, or client subscribe)
- **Appended** as live data flows from Hare
- **Read** by the Formula Engine for formula evaluation (updates LRU access time)
- **Grace period** — when all external subscribers disconnect, a configurable timer starts (default: 60s); resubscription cancels it
- **Dropped** when the grace period expires without reconnection, or explicitly via the gateway
- **Evicted** when global memory pressure requires it (LRU, entire ring removed)

## Client-initiated subscriptions

In addition to auto-provisioning (triggered by Formula Engine evaluation), clients can explicitly subscribe PVs via the REST API:

```
POST /vole/v1/pvs/subscribe          # body: {"pvs": ["PV:A", "PV:B"]}
POST /vole/v1/pvs/subscribe/{pv}     # single PV by path
```

This is useful for dashboards or batch readers that want pre-warmed buffers without maintaining a Hare WebSocket connection. See the [REST API docs](rest_api.md#subscribe-multi-pv) for full details.

### Grace period

When the last external Hare subscriber disconnects from a PV, Vole doesn't drop the buffer immediately. Instead, a **grace period** starts (configurable via `CANOPY_VOLE__BUFFER_GRACE_SECONDS`, default 60s). If a subscriber reconnects before the timer fires, the buffer stays warm. Otherwise, Vole unsubscribes from Hare and drops the ring.

This tolerates page refreshes, brief network blips, and tab switches without losing buffered data.

## Change notifications

Vole provides a push-based notification system that the Formula Engine uses for live formula subscriptions. When a ring buffer receives a new sample, Vole fires registered callbacks for that PV. This triggers the Formula Engine to re-evaluate any formulas that reference that PV — providing low-latency updates without polling.

Callbacks are fire-and-forget: exceptions in a callback are logged but don't affect the data path or other callbacks.

## Memory model

| Parameter | Default | Env var |
|-----------|---------|---------|
| Per-PV ring capacity | 500,000 samples | `CANOPY_VOLE__MAX_POINTS` |
| Global memory ceiling | 4 GB | `CANOPY_VOLE__GLOBAL_BYTES_MAX` |
| Estimated per-sample size | ~80 bytes | (fixed) |

With defaults, Vole can buffer approximately 100 PVs at full capacity (500k samples x 80 bytes = ~40 MB each, 100 PVs = ~4 GB).

When the global ceiling is exceeded:

1. Rings are sorted by last access time (oldest first)
2. Entire rings are evicted until total memory drops below the ceiling
3. Evicted PVs are unsubscribed from Hare
4. If a formula later references an evicted PV, auto-provisioning re-creates it

See [Configuration](configuration.md) for tuning these parameters.
