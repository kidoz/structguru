//! One bounded delivery queue, its worker and the ordering of successive generations.

use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError, Weak};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::PyString;

use super::{CALLBACK_DEPTH, DispatcherInner, Record, in_callback};

#[derive(Default)]
struct ChannelState {
    queue: VecDeque<Record>,
    unfinished_tasks: usize,
    accepting: bool,
    /// Producers that reserved delivery but have not yet finished inserting.
    producers: usize,
    /// Producers waiting for a free slot in block mode (observability only).
    blocked_producers: usize,
    /// Exact producer leases still between reservation and queue insertion.
    next_lease: u64,
    open_leases: BTreeSet<u64>,
    /// Records appended and records whose delivery finished, in total.
    accepted: u64,
    finished: u64,
    /// Undelivered record IDs and the producer leases that inserted them.
    accepted_leases: BTreeMap<u64, u64>,
    /// Flushers currently waiting; they need a wake-up on every step.
    flush_waiters: usize,
    /// Set when a flush gave up on a worker that stopped making progress.
    abandoned: bool,
}

/// Delivery order across the queue generations of one dispatcher.
///
/// Every generation takes a ticket when it starts, and its worker delivers
/// only while that ticket is the oldest one still out. So at most one worker
/// invokes sinks at a time, and a replacement generation never overtakes the
/// backlog of its predecessors, although producers fill its queue at once. A
/// ticket comes back when its worker exits or its generation is abandoned,
/// so a stuck sink holds later generations back only until a flush gives up.
#[derive(Default)]
pub(super) struct Sequencer {
    tickets: Mutex<Tickets>,
    turn: Condvar,
}

#[derive(Default)]
struct Tickets {
    next: u64,
    out: BTreeSet<u64>,
}

impl Sequencer {
    fn lock(&self) -> MutexGuard<'_, Tickets> {
        self.tickets.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn take(&self) -> u64 {
        let mut tickets = self.lock();
        let ticket = tickets.next;
        tickets.next += 1;
        tickets.out.insert(ticket);
        ticket
    }

    /// Wait until every earlier ticket is back, or `ticket` itself is.
    fn wait_turn(&self, ticket: u64) {
        let tickets = self.lock();
        let _tickets = self
            .turn
            .wait_while(tickets, |tickets| {
                tickets.out.contains(&ticket) && tickets.out.first() != Some(&ticket)
            })
            .unwrap_or_else(PoisonError::into_inner);
    }

    /// Return `ticket`; idempotent.
    fn give_back(&self, ticket: u64) {
        if self.lock().out.remove(&ticket) {
            self.turn.notify_all();
        }
    }
}

/// Returns a generation's ticket however its worker stops, a panic included.
struct Turn<'a>(&'a Channel);

impl Drop for Turn<'_> {
    fn drop(&mut self) {
        self.0.sequencer.give_back(self.0.ticket);
    }
}

/// One queue generation with producer-aware shutdown semantics.
///
/// One lock guards the queue, producer leases, and the accepting flag.
/// Producers reserve delivery while holding the registry lock, then wait for
/// queue space outside it. Retirement drains all outstanding reservations.
///
/// Fork: a child never touches an inherited generation. `fork_child` builds a
/// fresh dispatcher, and the vanished worker's `Arc` clone is never released,
/// so the inherited channel cannot drop and its stale thread handle is neither
/// joined nor detached (glibc may reuse that thread identity for a live thread).
pub(super) struct Channel {
    maxsize: usize,
    state: Mutex<ChannelState>,
    /// State changes producers, flushers, and lifecycle callers wait on:
    /// retirement, a freed slot, the last lease released, the last task done.
    condition: Condvar,
    /// Only the worker waits here, so a producer's notify can never wake a
    /// flusher instead of the worker.
    not_empty: Condvar,
    thread: Mutex<Option<JoinHandle<()>>>,
    /// This generation's place in the dispatcher's delivery order.
    sequencer: Arc<Sequencer>,
    ticket: u64,
    /// Mirrors `ChannelState::abandoned` for the per-sink check on delivery.
    halted: AtomicBool,
}

/// Records the worker takes from the queue per lock acquisition.
const DELIVERY_BATCH: usize = 64;

/// Result of offering a record to a generation.
pub(super) enum Offer {
    Accepted,
    /// Full in drop mode; the lease has been released.
    Full,
    /// Full in block mode; the lease is still held and the record returned.
    WouldBlock(Record),
    /// A flush abandoned the generation; the lease has been released and the
    /// record counts toward the abandoned total that flush reported.
    Abandoned,
}

impl Channel {
    pub(super) fn start(
        maxsize: usize,
        dispatcher: Weak<DispatcherInner>,
        sequencer: Arc<Sequencer>,
        fail_spawn: bool,
    ) -> PyResult<Arc<Channel>> {
        let ticket = sequencer.take();
        let channel = Arc::new(Channel {
            maxsize,
            state: Mutex::new(ChannelState {
                accepting: true,
                ..ChannelState::default()
            }),
            condition: Condvar::new(),
            not_empty: Condvar::new(),
            thread: Mutex::new(None),
            sequencer,
            ticket,
            halted: AtomicBool::new(false),
        });
        let worker = Arc::clone(&channel);
        let spawned = if fail_spawn {
            Err(std::io::Error::other(
                "injected callable worker spawn failure",
            ))
        } else {
            std::thread::Builder::new()
                .name("structguru-callable-sinks".to_owned())
                .spawn(move || worker.run(dispatcher))
        };
        let handle = match spawned {
            Ok(handle) => handle,
            Err(error) => {
                channel.sequencer.give_back(ticket);
                return Err(PyRuntimeError::new_err(format!(
                    "unable to spawn callable sink dispatch worker: {error}"
                )));
            }
        };
        *channel.lock_thread() = Some(handle);
        Ok(channel)
    }

    fn lock(&self) -> MutexGuard<'_, ChannelState> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn lock_thread(&self) -> MutexGuard<'_, Option<JoinHandle<()>>> {
        self.thread.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn is_full(&self, state: &ChannelState) -> bool {
        self.maxsize > 0 && state.queue.len() >= self.maxsize
    }

    fn append(&self, state: &mut ChannelState, lease_id: u64, mut record: Record) {
        record.accepted_id = state.accepted;
        state.accepted_leases.insert(record.accepted_id, lease_id);
        state.queue.push_back(record);
        state.unfinished_tasks += 1;
        state.accepted += 1;
        self.not_empty.notify_one();
    }

    fn release_lease(&self, state: &mut ChannelState, lease_id: u64) {
        state.producers -= 1;
        let removed = state.open_leases.remove(&lease_id);
        debug_assert!(removed);
        if state.producers == 0 || state.flush_waiters > 0 {
            self.condition.notify_all();
        }
        if state.producers == 0 {
            self.not_empty.notify_all();
        }
    }

    pub(super) fn cancel_unpublished(&self) {
        self.retire();
        self.sequencer.give_back(self.ticket);
    }

    pub(super) fn depth(&self) -> usize {
        self.lock().queue.len()
    }

    pub(super) fn is_abandoned(&self) -> bool {
        self.lock().abandoned
    }

    /// Wait until `done(state)`, or give up once `progress(state)` has not
    /// advanced for `stall`. Returns the guard and whether `done` was reached.
    fn wait_until<'a>(
        &'a self,
        mut state: MutexGuard<'a, ChannelState>,
        stall: Option<Duration>,
        done: impl Fn(&ChannelState) -> bool,
        progress: impl Fn(&ChannelState) -> u64,
    ) -> (MutexGuard<'a, ChannelState>, bool) {
        // A limit beyond the clock's range (an infinite timeout) is no limit.
        let deadline_after = |now: Instant| stall.and_then(|limit| now.checked_add(limit));
        let mut last = progress(&state);
        let mut deadline = deadline_after(Instant::now());
        while !done(&state) {
            match deadline {
                Some(at) => {
                    let now = Instant::now();
                    if now >= at {
                        return (state, false);
                    }
                    let (next, _) = self
                        .condition
                        .wait_timeout(state, at - now)
                        .unwrap_or_else(PoisonError::into_inner);
                    state = next;
                    let current = progress(&state);
                    if current != last {
                        last = current;
                        deadline = deadline_after(Instant::now());
                    }
                }
                None => {
                    state = self
                        .condition
                        .wait(state)
                        .unwrap_or_else(PoisonError::into_inner);
                }
            }
        }
        (state, true)
    }

    /// Reserve one producer before a lifecycle transition can close the queue.
    pub(super) fn reserve(&self) -> Option<u64> {
        let mut state = self.lock();
        if !state.accepting {
            return None;
        }
        let lease_id = state.next_lease;
        state.next_lease += 1;
        state.producers += 1;
        state.open_leases.insert(lease_id);
        Some(lease_id)
    }

    /// Insert a reserved record if there is room, releasing the lease unless
    /// the caller must go on to wait (`Offer::WouldBlock`).
    pub(super) fn offer(&self, lease_id: u64, record: Record, blocking: bool) -> Offer {
        let mut state = self.lock();
        if state.abandoned {
            // No worker will take it; the abandoning flush counted this lease.
            self.release_lease(&mut state, lease_id);
            return Offer::Abandoned;
        }
        if self.is_full(&state) {
            if !blocking {
                self.release_lease(&mut state, lease_id);
                return Offer::Full;
            }
            return Offer::WouldBlock(record);
        }
        self.append(&mut state, lease_id, record);
        self.release_lease(&mut state, lease_id);
        Offer::Accepted
    }

    /// Wait for a slot, insert, and release the lease. Callers detach from the
    /// interpreter first: the worker needs it to free a slot. Returns
    /// `Offer::Abandoned` when the generation was abandoned while waiting.
    pub(super) fn put_blocking(&self, lease_id: u64, record: Record) -> Offer {
        let mut state = self.lock();
        state.blocked_producers += 1;
        while self.is_full(&state) && !state.abandoned {
            state = self
                .condition
                .wait(state)
                .unwrap_or_else(PoisonError::into_inner);
        }
        state.blocked_producers -= 1;
        if state.abandoned {
            self.release_lease(&mut state, lease_id);
            return Offer::Abandoned;
        }
        self.append(&mut state, lease_id, record);
        self.release_lease(&mut state, lease_id);
        Offer::Accepted
    }

    /// Wait for producers that reserved delivery before this call, then for
    /// every record accepted by then. Records other threads enqueue afterwards
    /// are not waited for, so a flush under sustained load is bounded by the
    /// queue instead of waiting for a moment when it happens to be empty.
    ///
    /// With `stall`, a worker that makes no progress for that long (a sink that
    /// never returns) is abandoned: the generation stops accepting, producers
    /// holding a lease give up their records, later generations may deliver,
    /// and the number of records lost is returned: accepted records left
    /// undelivered plus the records of those producers. Returns at once
    /// inside a sink callback: a callback cannot wait for its own worker.
    /// Callers detach from the interpreter first.
    pub(super) fn flush(&self, stall: Option<Duration>) -> usize {
        if in_callback() {
            return 0;
        }
        let (retired, abandoned) = {
            let mut state = self.lock();
            if state.abandoned {
                return 0;
            }
            state.flush_waiters += 1;
            let lease_target = state.next_lease;
            let accepted_target = state.accepted;
            // A finished delivery is progress too: a producer blocked on a full
            // queue settles its lease only once the worker's batch is done.
            // Later leases neither satisfy this flush nor extend its deadline.
            // Another flusher abandoning the generation ends the wait as well.
            let (next, mut drained) = self.wait_until(
                state,
                stall,
                |state| {
                    state.abandoned
                        || state
                            .open_leases
                            .iter()
                            .all(|lease_id| *lease_id >= lease_target)
                },
                |state| {
                    state
                        .open_leases
                        .iter()
                        .take_while(|lease_id| **lease_id < lease_target)
                        .count() as u64
                        + state.finished
                },
            );
            state = next;
            if drained && !state.abandoned {
                let accepted_target = state
                    .accepted_leases
                    .iter()
                    .filter(|(_, lease_id)| **lease_id < lease_target)
                    .map(|(accepted_id, _)| *accepted_id + 1)
                    .fold(accepted_target, u64::max);
                let (next, finished) = self.wait_until(
                    state,
                    stall,
                    |state| state.abandoned || state.finished >= accepted_target,
                    |state| state.finished,
                );
                state = next;
                drained = finished;
            }
            state.flush_waiters -= 1;
            if state.abandoned {
                // The flusher that abandoned the generation reported its
                // records; they must not be counted twice.
                return 0;
            }
            if drained {
                (!state.accepting, None)
            } else {
                state.abandoned = true;
                state.accepting = false;
                self.halted.store(true, Ordering::Release);
                // Every producer still holding a lease finds the generation
                // abandoned and gives up its record.
                let abandoned = state.unfinished_tasks + state.producers;
                self.condition.notify_all();
                self.not_empty.notify_all();
                (false, Some(abandoned))
            }
        };
        if retired {
            self.join();
        }
        let Some(abandoned) = abandoned else {
            return 0;
        };
        // The stuck worker never delivers again; later generations may.
        self.sequencer.give_back(self.ticket);
        abandoned
    }

    /// Queued records of an abandoned generation, which no worker will take.
    pub(super) fn take_orphans(&self) -> Vec<Record> {
        let mut state = self.lock();
        if !state.abandoned {
            return Vec::new();
        }
        state.queue.drain(..).collect()
    }

    /// Reject new producers without waiting for callbacks or queue space.
    pub(super) fn retire(&self) {
        let mut state = self.lock();
        state.accepting = false;
        self.condition.notify_all();
        self.not_empty.notify_all();
    }

    /// Reject new producers and stop after every accepted producer finishes.
    /// Both `drain` values wait behind every accepted record, as the Python
    /// dispatcher always did; see `flush` for `stall` and the return value.
    fn close(&self, drain: bool, stall: Option<Duration>) -> usize {
        let _ = drain;
        self.retire();
        if in_callback() {
            return 0;
        }
        self.flush(stall)
    }

    fn join(&self) {
        if self.is_abandoned() {
            // The worker is stuck in a sink; leave the handle to detach on drop.
            return;
        }
        let handle = self.lock_thread().take();
        if let Some(handle) = handle {
            let _ = handle.join();
        }
    }

    pub(super) fn is_alive(&self) -> bool {
        self.lock_thread()
            .as_ref()
            .is_some_and(|handle| !handle.is_finished())
    }

    /// Block until this generation is retired or `timeout` elapses.
    fn wait_retired(&self, timeout: Duration) -> bool {
        let state = self.lock();
        let (state, _) = self
            .condition
            .wait_timeout_while(state, timeout, |state| state.accepting)
            .unwrap_or_else(PoisonError::into_inner);
        !state.accepting
    }

    fn run(self: Arc<Self>, dispatcher: Weak<DispatcherInner>) {
        let _turn = Turn(&self);
        // Every callback this thread runs is nested.
        CALLBACK_DEPTH.with(|depth| depth.set(1));
        let mut batch: Vec<Record> = Vec::with_capacity(DELIVERY_BATCH);
        let mut has_turn = false;
        loop {
            {
                let mut state = self.lock();
                loop {
                    if !state.queue.is_empty() {
                        break;
                    }
                    // A leased producer may still append after retirement, so
                    // the worker only stops once the queue is empty and no
                    // lease is held.
                    if !state.accepting && state.producers == 0 {
                        return;
                    }
                    // A flush gave up on this generation. Whatever the stuck
                    // callback was doing, stop here rather than attaching to
                    // the interpreter again: by the time it returns the
                    // interpreter may be finalizing.
                    if state.abandoned {
                        return;
                    }
                    state = self
                        .not_empty
                        .wait(state)
                        .unwrap_or_else(PoisonError::into_inner);
                }
            }
            if !has_turn {
                // Records wait here, still accepted, until every earlier
                // generation has finished or been abandoned.
                self.sequencer.wait_turn(self.ticket);
                has_turn = true;
            }
            // Stay attached while work remains, as a Python worker thread holds
            // the interpreter between switch intervals. Attaching per record
            // would hand the interpreter back and forth with a producer blocked
            // on a full queue for every slot freed. Callbacks run Python code,
            // so the interpreter's own switching still applies inside them.
            if self.is_abandoned() {
                return;
            }
            Python::attach(|py| {
                loop {
                    {
                        let mut state = self.lock();
                        let count = state.queue.len().min(DELIVERY_BATCH);
                        if count == 0 || state.abandoned {
                            break;
                        }
                        batch.extend(state.queue.drain(..count));
                        if state.producers > 0 {
                            self.condition.notify_all(); // producers may wait for these slots
                        }
                    }
                    let mut records = batch.drain(..);
                    while let Some(record) = records.next() {
                        self.deliver(py, &dispatcher, &record);
                        let accepted_id = record.accepted_id;
                        drop(record);
                        let mut state = self.lock();
                        state.accepted_leases.remove(&accepted_id);
                        state.unfinished_tasks -= 1;
                        state.finished += 1;
                        if state.unfinished_tasks == 0 || state.flush_waiters > 0 {
                            self.condition.notify_all();
                        }
                        // The delivery that just finished may be the one a
                        // flush gave up on; stop before starting another.
                        if state.abandoned {
                            drop(state);
                            // Taken from the queue but never delivered: their
                            // sinks must not wait on them (see `remove`).
                            if let Some(dispatcher) = dispatcher.upgrade() {
                                for record in records.by_ref() {
                                    dispatcher.settle(py, &record.sinks);
                                }
                            }
                            break;
                        }
                    }
                }
            });
        }
    }

    fn deliver(&self, py: Python<'_>, dispatcher: &Weak<DispatcherInner>, record: &Record) {
        let dispatcher = dispatcher.upgrade();
        let line = PyString::new(py, &record.line);
        for sink in record.sinks.iter() {
            // Once a flush gives up on this generation, its worker delivers
            // nothing more, not even the rest of a record it has started.
            if self.halted.load(Ordering::Acquire) {
                break;
            }
            // Worker callbacks cannot interrupt the caller: every failure,
            // `BaseException` subclasses included, is counted and reported.
            let delivered = match &sink.level_callback {
                Some(callback) => callback.bind(py).call1((&line, record.level)),
                None => sink.callback.bind(py).call1((&line,)),
            };
            if let Err(error) = delivered
                && let Some(dispatcher) = &dispatcher
            {
                dispatcher.note_error(py, &error);
            }
        }
        // Account for the delivery before the record counts as done, so a
        // flush() observes every consequence of delivery.
        if let Some(dispatcher) = dispatcher {
            dispatcher.settle(py, &record.sinks);
        }
    }
}

/// Python handle to one queue generation, for lifecycle tests and metrics.
#[pyclass(name = "DispatchChannel", frozen)]
pub struct DispatchChannel {
    pub(super) inner: Arc<Channel>,
}

#[pymethods]
impl DispatchChannel {
    /// Whether the generation still accepts new producers.
    #[getter]
    fn accepting(&self) -> bool {
        self.inner.lock().accepting
    }

    /// Records queued and not yet taken by the worker.
    #[getter]
    fn qsize(&self) -> usize {
        self.inner.lock().queue.len()
    }

    /// Records accepted whose delivery has not completed.
    #[getter]
    fn unfinished_tasks(&self) -> usize {
        self.inner.lock().unfinished_tasks
    }

    /// Producers currently waiting for a free slot in block mode.
    #[getter]
    fn blocked_producers(&self) -> usize {
        self.inner.lock().blocked_producers
    }

    /// Whether the worker thread is still running.
    fn is_alive(&self) -> bool {
        self.inner.is_alive()
    }

    /// Wait up to `timeout` seconds for the generation to be retired.
    fn wait_retired(&self, py: Python<'_>, timeout: f64) -> bool {
        let timeout = Duration::try_from_secs_f64(timeout.max(0.0)).unwrap_or(Duration::MAX);
        py.detach(|| self.inner.wait_retired(timeout))
    }

    /// Reject new producers without waiting.
    fn retire(&self) {
        self.inner.retire();
    }

    /// Hold a producer lease for deterministic lifecycle regression tests.
    fn reserve_for_test(&self) -> PyResult<u64> {
        self.inner
            .reserve()
            .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("channel is retired"))
    }

    /// Release a lease returned by `reserve_for_test` without queueing a record.
    fn release_lease_for_test(&self, lease_id: u64) {
        let mut state = self.inner.lock();
        self.inner.release_lease(&mut state, lease_id);
    }

    /// Wait for producers and queued work; no-op inside a sink callback.
    fn flush(&self, py: Python<'_>) {
        py.detach(|| {
            self.inner.flush(None);
        });
    }

    /// Retire, optionally drain, and join the worker; idempotent.
    #[pyo3(signature = (*, drain))]
    fn close(&self, py: Python<'_>, drain: bool) {
        py.detach(|| {
            self.inner.close(drain, None);
        });
    }
}
