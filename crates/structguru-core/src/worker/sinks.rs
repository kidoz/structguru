//! Native destinations for already-rendered records.

use super::SinkError;
#[cfg(unix)]
use std::fs::File;
#[cfg(unix)]
use std::io::ErrorKind;
use std::io::Write;
#[cfg(unix)]
use std::mem::ManuallyDrop;
use std::sync::{Arc, Mutex};

pub trait StringSink: Send {
    /// Cleanup that may run in a forked child without acquiring inherited locks.
    fn fork_cleanup(&self) -> Vec<Arc<dyn Fn() + Send + Sync>> {
        Vec::new()
    }

    fn write(&mut self, message: String) -> Result<(), SinkError>;

    fn flush(&mut self) -> Result<(), SinkError> {
        Ok(())
    }

    /// Drain child failure counts, including failures hidden by partial success.
    /// Simple sinks report their failures through Result and use this default.
    fn take_errors(&mut self) -> u64 {
        0
    }
}

#[derive(Default)]
pub struct NullSink;

impl StringSink for NullSink {
    fn write(&mut self, _message: String) -> Result<(), SinkError> {
        Ok(())
    }
}

#[derive(Clone, Default)]
pub struct MemorySinkHandle {
    messages: Arc<Mutex<Vec<String>>>,
}

impl MemorySinkHandle {
    pub fn messages(&self) -> Vec<String> {
        self.messages
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone()
    }
}

pub struct MemorySink {
    handle: MemorySinkHandle,
}

impl MemorySink {
    pub fn new() -> (Self, MemorySinkHandle) {
        let handle = MemorySinkHandle::default();
        (
            Self {
                handle: handle.clone(),
            },
            handle,
        )
    }
}

impl StringSink for MemorySink {
    fn write(&mut self, message: String) -> Result<(), SinkError> {
        self.handle
            .messages
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .push(message);
        Ok(())
    }
}

pub struct WriteSink<W> {
    writer: W,
}

impl<W> WriteSink<W> {
    pub fn new(writer: W) -> Self {
        Self { writer }
    }

    pub fn into_inner(self) -> W {
        self.writer
    }
}

impl<W> StringSink for WriteSink<W>
where
    W: Write + Send,
{
    fn write(&mut self, message: String) -> Result<(), SinkError> {
        self.writer
            .write_all(message.as_bytes())
            .map_err(|err| SinkError::new(err.to_string()))
    }

    fn flush(&mut self) -> Result<(), SinkError> {
        self.writer
            .flush()
            .map_err(|err| SinkError::new(err.to_string()))
    }
}

/// Sink that writes each record to the process's standard output.
///
/// On unix every record is one `write_all` straight to file descriptor 1, with
/// no user-space buffer and no lock. `std::io::stdout()` guards a process-global
/// lock that the parent's worker may hold at `fork()`, and a forked child's
/// replacement worker would then block on it forever. The descriptor is looked
/// up by number on every write and is never duplicated or closed, so output
/// follows a later `dup2` onto fd 1 (pytest's `capfd`, daemonizers), and a
/// closed fd 1 is a counted sink error instead of a silently swallowed write.
#[derive(Debug, Default)]
pub struct StdoutSink;

impl StringSink for StdoutSink {
    fn write(&mut self, message: String) -> Result<(), SinkError> {
        write_stdout(message.as_bytes()).map_err(|err| SinkError::new(err.to_string()))
    }

    #[cfg(not(unix))]
    fn flush(&mut self) -> Result<(), SinkError> {
        std::io::stdout()
            .flush()
            .map_err(|err| SinkError::new(err.to_string()))
    }
}

#[cfg(unix)]
fn write_stdout(bytes: &[u8]) -> std::io::Result<()> {
    use std::os::fd::FromRawFd;

    // SAFETY: the handle borrows fd 1 for this one write and `ManuallyDrop`
    // keeps it from ever being closed. This is how the standard library's own
    // raw stdout writes; a closed fd 1 only makes `write` fail with EBADF.
    let mut stdout = ManuallyDrop::new(unsafe { File::from_raw_fd(1) });
    let mut pending = bytes;
    while !pending.is_empty() {
        match stdout.write(pending) {
            // A non-blocking fd 1 whose pipe is full reports `WouldBlock`, as
            // when a parent or a pipe transport left the flag on. Wait for
            // room and resume with the unwritten bytes: block mode loses
            // nothing to a slow sink, and the line is never left torn. A
            // stalled pipe is bounded by the flush() and close() abandonment.
            Err(err) if err.kind() == ErrorKind::WouldBlock => wait_writable()?,
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            Ok(0) => {
                return Err(std::io::Error::new(
                    ErrorKind::WriteZero,
                    "stdout write wrote nothing",
                ));
            }
            Ok(written) => pending = &pending[written..],
            Err(err) => return Err(err),
        }
    }
    Ok(())
}

/// Block until fd 1 can accept a write; a signal only restarts the wait.
#[cfg(unix)]
fn wait_writable() -> std::io::Result<()> {
    loop {
        let mut descriptor = libc::pollfd {
            fd: 1,
            events: libc::POLLOUT,
            revents: 0,
        };
        // SAFETY: `poll` reads the one `pollfd` and writes only its `revents`.
        if unsafe { libc::poll(&mut descriptor, 1, -1) } >= 0 {
            return Ok(());
        }
        let error = std::io::Error::last_os_error();
        if error.kind() != ErrorKind::Interrupted {
            return Err(error);
        }
    }
}

#[cfg(not(unix))]
fn write_stdout(bytes: &[u8]) -> std::io::Result<()> {
    std::io::stdout().write_all(bytes)
}

pub struct FailingSink {
    handle: MemorySinkHandle,
    fail_after: usize,
    attempts: usize,
}

impl FailingSink {
    pub fn new(fail_after: usize) -> (Self, MemorySinkHandle) {
        let handle = MemorySinkHandle::default();
        (
            Self {
                handle: handle.clone(),
                fail_after,
                attempts: 0,
            },
            handle,
        )
    }
}

impl StringSink for FailingSink {
    fn write(&mut self, message: String) -> Result<(), SinkError> {
        if self.attempts >= self.fail_after {
            self.attempts += 1;
            return Err(SinkError::new("test sink write failed"));
        }

        self.attempts += 1;
        self.handle
            .messages
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .push(message);
        Ok(())
    }
}

/// Fan-out sink: writes every message to all child sinks.
///
/// One child failing does not stop the others; `write` returns `Err` only when
/// every child fails (so the worker continues draining and counts partial
/// failures via `sink_errors`).
pub struct MultiSink {
    sinks: Vec<Box<dyn StringSink>>,
    errors: u64,
}

impl MultiSink {
    pub fn new(sinks: Vec<Box<dyn StringSink>>) -> Self {
        Self { sinks, errors: 0 }
    }
}

impl StringSink for MultiSink {
    fn fork_cleanup(&self) -> Vec<Arc<dyn Fn() + Send + Sync>> {
        self.sinks
            .iter()
            .flat_map(|sink| sink.fork_cleanup())
            .collect()
    }

    fn write(&mut self, message: String) -> Result<(), SinkError> {
        let mut last_err: Option<SinkError> = None;
        let mut ok_count = 0;
        for sink in &mut self.sinks {
            // Clone for all but the last sink to avoid an owned copy per child.
            let result = sink.write(message.clone());
            self.errors += sink.take_errors().max(u64::from(result.is_err()));
            match result {
                Ok(()) => ok_count += 1,
                Err(err) => last_err = Some(err),
            }
        }
        if ok_count == 0 {
            Err(last_err.unwrap_or_else(|| SinkError::new("multi-sink has no children")))
        } else {
            Ok(())
        }
    }

    fn flush(&mut self) -> Result<(), SinkError> {
        let mut last_err: Option<SinkError> = None;
        for sink in &mut self.sinks {
            let result = sink.flush();
            self.errors += sink.take_errors().max(u64::from(result.is_err()));
            if let Err(err) = result {
                last_err = Some(err);
            }
        }
        // flush is best-effort; report the last error but don't suppress others
        last_err.map(Err).unwrap_or(Ok(()))
    }

    fn take_errors(&mut self) -> u64 {
        std::mem::take(&mut self.errors)
    }
}
