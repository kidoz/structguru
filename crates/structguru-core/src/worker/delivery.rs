//! Background writer loop and terminal-state notification.

use super::{StringSink, WorkerShared};
use std::sync::Arc;

/// Marks the worker done however `worker_loop` exits, a sink panic included,
/// so flushers and `close()` wake instead of waiting on a dead thread forever.
struct WorkerExit {
    shared: Arc<WorkerShared>,
}

impl Drop for WorkerExit {
    fn drop(&mut self) {
        let mut state = self
            .shared
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if state.worker_done {
            // The normal exit path already reported itself.
            return;
        }
        // A panic in the sink killed the loop. The interrupted operation
        // counts as a sink error, and the writer closes for good: nothing
        // will ever drain again, so producers must be rejected and woken
        // rather than accumulate or wait for space that never frees.
        state.counters.sink_errors += 1;
        state.closed = true;
        state.worker_done = true;
        state.flush_targets.clear();
        self.shared.available.notify_all();
        self.shared.drained.notify_all();
        self.shared.space.notify_all();
    }
}

pub(super) fn worker_loop(shared: Arc<WorkerShared>, mut sink: Box<dyn StringSink>) {
    let _exit = WorkerExit {
        shared: Arc::clone(&shared),
    };
    loop {
        let message = {
            let mut state = shared
                .state
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            loop {
                // Set by `abandon_stalled` while this thread is between records
                // or blocked in the sink. The queue has been discarded. Stop
                // without flushing: the sink is what stalled.
                if state.worker_done {
                    return;
                }
                while state.paused && !state.closed {
                    state = shared
                        .available
                        .wait(state)
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                }
                if state.worker_done {
                    return;
                }
                if let Some(message) = state.queue.pop_front() {
                    state.counters.dequeued += 1;
                    state.in_flight += 1;
                    shared.space.notify_one(); // a slot freed — wake a blocked producer
                    break message;
                }
                if state.closed {
                    drop(state);
                    let flush_result = sink.flush();
                    let errors = sink.take_errors().max(u64::from(flush_result.is_err()));
                    let mut state = shared
                        .state
                        .lock()
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                    state.counters.sink_errors += errors;
                    state.flushed_through = state.counters.completed;
                    state.flush_targets.clear();
                    state.worker_done = true;
                    shared.drained.notify_all();
                    return;
                }
                state = shared
                    .available
                    .wait(state)
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
            }
        };

        let result = sink.write(message);
        let errors = sink.take_errors().max(u64::from(result.is_err()));
        let mut state = shared
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        state.counters.sink_errors += errors;
        if result.is_ok() {
            state.counters.written += 1;
        }
        state.counters.completed += 1;
        if state.worker_done {
            // Abandoned during this write. Its outcome is counted above. Do not
            // flush or take another record; both can block on the stalled sink.
            state.in_flight -= 1;
            state.flush_targets.clear();
            shared.drained.notify_all();
            return;
        }
        // Flush the sink when the queue is empty or a flusher's target record
        // has just completed; `in_flight` stays raised until the sink flushed.
        let should_flush = state.queue.is_empty()
            || state
                .flush_targets
                .front()
                .is_some_and(|&target| state.counters.completed >= target);
        if !should_flush {
            state.in_flight -= 1;
        }
        drop(state);

        if should_flush {
            let flush_result = sink.flush();
            let errors = sink.take_errors().max(u64::from(flush_result.is_err()));
            let mut state = shared
                .state
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            state.counters.sink_errors += errors;
            state.flushed_through = state.counters.completed;
            while state
                .flush_targets
                .front()
                .is_some_and(|&target| target <= state.flushed_through)
            {
                state.flush_targets.pop_front();
            }
            state.in_flight -= 1;
            shared.drained.notify_all();
        }
    }
}
