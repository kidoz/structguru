use std::collections::VecDeque;
use std::fmt;
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use std::mem::ManuallyDrop;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SinkError {
    message: String,
    spawn_failure: bool,
}

impl SinkError {
    pub fn is_spawn_failure(&self) -> bool {
        self.spawn_failure
    }

    pub fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
            spawn_failure: false,
        }
    }
}

impl fmt::Display for SinkError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.message)
    }
}

impl std::error::Error for SinkError {}

/// Why one enqueue failed, captured while holding the queue lock.
#[derive(Debug, PartialEq, Eq)]
pub enum EnqueueError {
    Full(String),
    Closed(String),
}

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

/// Share the lock descriptor with the writer's fork cleanup. The vanished
/// worker owns the sink in a child, so normal Drop cannot close its descriptor.
struct InheritedLock {
    file: ManuallyDrop<File>,
    #[cfg(unix)]
    owner_pid: u32,
    closed: AtomicBool,
}

impl InheritedLock {
    fn new(file: File) -> Self {
        Self {
            file: ManuallyDrop::new(file),
            #[cfg(unix)]
            owner_pid: std::process::id(),
            closed: AtomicBool::new(false),
        }
    }

    fn file(&self) -> Result<&File, SinkError> {
        #[cfg(unix)]
        if self.owner_pid != std::process::id() {
            return Err(SinkError::new(
                "inherited file sink must be rebuilt after fork",
            ));
        }
        if self.closed.load(Ordering::Acquire) {
            return Err(SinkError::new("file sink lock is closed"));
        }
        Ok(&self.file)
    }

    fn close_in_child(&self) {
        #[cfg(unix)]
        if self.owner_pid != std::process::id() && !self.closed.swap(true, Ordering::AcqRel) {
            use std::os::fd::{AsRawFd, FromRawFd};
            // SAFETY: only the parent worker uses this File. It cannot survive
            // in a child, and inherited writer methods reject access by PID.
            // ManuallyDrop plus `closed` prevents any subsequent double close.
            // Close rather than unlock: unlocking would release the parent's
            // shared open-file-description lock while it is still writing.
            drop(unsafe { File::from_raw_fd(self.file.as_raw_fd()) });
        }
    }
}

impl Drop for InheritedLock {
    fn drop(&mut self) {
        if !self.closed.load(Ordering::Acquire) {
            // SAFETY: this is the last owner and child cleanup has not closed it.
            unsafe { ManuallyDrop::drop(&mut self.file) };
        }
    }
}

/// Rotating file sink mirroring CPython's `logging.handlers.RotatingFileHandler`.
///
/// Writes to `path`; when the cumulative written bytes reach `max_bytes`, the
/// file is rotated: the active file becomes `path.1`, `.1 → .2`, …, and the
/// oldest backup beyond `backup_count` is deleted. A fresh active file is then
/// opened. `max_bytes == 0` disables rotation. The size check happens before
/// each write, matching CPython's `RotatingFileHandler` behavior.
///
/// Writers sharing one path coordinate every rotation through an owner-only
/// sidecar lock file. This keeps prefork workers from renaming or deleting each
/// other's active files and backups. A relative `path` is resolved against the
/// working directory once, at construction, so a later `chdir` cannot move it.
pub struct RotatingFileSink {
    /// Unbuffered: each record is one `write_all`, so a failed record is never
    /// retained in memory and written later.
    file: Option<File>,
    lock_file: Arc<InheritedLock>,
    path: PathBuf,
    max_bytes: usize,
    backup_count: usize,
    bytes_written: usize,
    /// (device, inode) of the open active handle; `None` when unknown.
    active_identity: Option<(u64, u64)>,
    /// A failed write left a partial line without its newline in the active
    /// file; the next record starts on a new line so the two stay separate.
    torn: bool,
}

/// Stable identity of a file for rotation detection (unix only; `None` elsewhere).
fn file_identity(meta: &fs::Metadata) -> Option<(u64, u64)> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        Some((meta.dev(), meta.ino()))
    }
    #[cfg(not(unix))]
    {
        let _ = meta;
        None
    }
}

impl RotatingFileSink {
    /// Like [`Self::with_lock_timeout`] with the documented stall bound (10 s).
    pub fn new(
        path: impl Into<PathBuf>,
        max_bytes: usize,
        backup_count: usize,
    ) -> Result<Self, SinkError> {
        Self::with_lock_timeout(path, max_bytes, backup_count, Duration::from_secs(10))
    }

    /// Open `path` for append (created if missing), waiting at most
    /// `lock_timeout` for the sidecar lock. Parent directories are created if
    /// they do not exist (a small convenience over CPython). A holder that
    /// never releases it, such as a sibling worker stopped inside its write
    /// section, is an error instead of a wait without end.
    pub fn with_lock_timeout(
        path: impl Into<PathBuf>,
        max_bytes: usize,
        backup_count: usize,
        lock_timeout: Duration,
    ) -> Result<Self, SinkError> {
        let path =
            std::path::absolute(path.into()).map_err(|err| SinkError::new(err.to_string()))?;
        if let Some(parent) = path.parent()
            && !parent.as_os_str().is_empty()
        {
            fs::create_dir_all(parent).map_err(|err| SinkError::new(err.to_string()))?;
        }
        let lock_file = open_lock(&path)?;
        lock_exclusive_within(&lock_file, lock_timeout)?;
        let opened = open_append(&path);
        let unlock_result = File::unlock(&lock_file);
        let file = opened?;
        unlock_result.map_err(|err| SinkError::new(err.to_string()))?;
        let meta = file
            .metadata()
            .map_err(|err| SinkError::new(err.to_string()))?;
        let bytes_written = meta.len() as usize;
        let active_identity = file_identity(&meta);
        Ok(Self {
            file: Some(file),
            lock_file: Arc::new(InheritedLock::new(lock_file)),
            path,
            max_bytes,
            backup_count,
            bytes_written,
            active_identity,
            torn: false,
        })
    }

    fn rotates(&self) -> bool {
        self.max_bytes > 0 && self.backup_count > 0
    }

    /// Open the active path and track the new handle's identity and size.
    fn reopen(&mut self) -> Result<(), SinkError> {
        let file = open_append(&self.path)?;
        let meta = file.metadata().ok();
        self.bytes_written = meta.as_ref().map_or(0, |meta| meta.len() as usize);
        self.active_identity = meta.as_ref().and_then(file_identity);
        self.torn = false;
        self.file = Some(file);
        Ok(())
    }

    fn rotate(&mut self) -> Result<(), SinkError> {
        // Drop the active handle before renaming. Windows does not permit
        // renaming a file while this process still has it open.
        self.file = None;

        // Perform the rename shuffle, but ALWAYS reopen an active handle
        // afterwards — even if a step failed partway (disk full, permission
        // change, a backup held open on Windows). Leaving `self.file` as `None`
        // would make the next write/flush unusable; historically that path
        // panicked and killed the worker thread, hanging every logging caller.
        let shuffle = self.shuffle_backups();
        match self.reopen() {
            // The reopened size is 0 after a successful rotation (fresh active
            // file), or the surviving size if the active rename failed, so the
            // threshold check stays meaningful.
            Ok(()) => shuffle,
            // Reopen failed too: surface the original shuffle error if any,
            // otherwise the reopen error. `self.file` stays `None`; write
            // recovers by retrying the open rather than panicking.
            Err(reopen) => Err(shuffle.err().unwrap_or(reopen)),
        }
    }

    /// Delete the oldest backup and shift `.i → .(i+1)`, then `active → .1`.
    fn shuffle_backups(&self) -> Result<(), SinkError> {
        if self.backup_count == 0 {
            return Ok(());
        }
        let oldest = backup_path(&self.path, self.backup_count);
        if oldest.exists() {
            fs::remove_file(&oldest).map_err(|err| SinkError::new(err.to_string()))?;
        }
        for i in (1..self.backup_count).rev() {
            let from = backup_path(&self.path, i);
            let to = backup_path(&self.path, i + 1);
            if from.exists() {
                fs::rename(&from, &to).map_err(|err| SinkError::new(err.to_string()))?;
            }
        }
        let first = backup_path(&self.path, 1);
        fs::rename(&self.path, &first).map_err(|err| SinkError::new(err.to_string()))
    }

    /// Reopen the active path after another process or an external tool
    /// (logrotate) renamed or deleted it, or after a failed reopen left no
    /// handle. Never panics: a reopen failure is a countable sink error.
    fn refresh_active_file(&mut self) -> Result<(), SinkError> {
        // Fast path: one stat. If the path still resolves to the handle we hold,
        // nobody rotated it; only refresh the size (another writer may have
        // appended) and keep the handle open.
        if self.file.is_some() {
            match self.active_identity {
                Some(active) => {
                    if let Ok(meta) = fs::metadata(&self.path)
                        && file_identity(&meta) == Some(active)
                    {
                        self.bytes_written = meta.len() as usize;
                        return Ok(());
                    }
                }
                // Without file identities (non-unix) only a coordinated
                // rotation can replace the active file.
                None if !self.rotates() => return Ok(()),
                None => {}
            }
        }
        self.file = None;
        self.reopen()
    }

    fn write_locked(&mut self, message: String) -> Result<(), SinkError> {
        self.refresh_active_file()?;
        // Match RotatingFileHandler: when the active file is non-empty, roll
        // before writing the record that would reach or cross the threshold.
        if self.rotates()
            && self.bytes_written > 0
            && self.bytes_written.saturating_add(message.len()) >= self.max_bytes
        {
            self.rotate()?;
        }
        if let Some(file) = self.file.as_mut() {
            let len = file
                .metadata()
                .map_err(|err| SinkError::new(err.to_string()))?
                .len();
            self.torn = if len == 0 {
                false
            } else {
                file.seek(SeekFrom::End(-1))
                    .map_err(|err| SinkError::new(err.to_string()))?;
                let mut tail = [0];
                file.read_exact(&mut tail)
                    .map_err(|err| SinkError::new(err.to_string()))?;
                tail[0] != b'\n'
            };
        }
        let terminated;
        let bytes = if self.torn {
            terminated = ["\n", message.as_str()].concat();
            terminated.as_bytes()
        } else {
            message.as_bytes()
        };
        let Some(file) = self.file.as_mut() else {
            return Err(SinkError::new("rotating file sink has no active file"));
        };
        let (written, result) = write_counted(file, bytes);
        self.bytes_written += written;
        if written > 0 {
            self.torn = bytes[written - 1] != b'\n';
        }
        result.map_err(|err| SinkError::new(err.to_string()))
    }
}

impl StringSink for RotatingFileSink {
    fn fork_cleanup(&self) -> Vec<Arc<dyn Fn() + Send + Sync>> {
        let lock = Arc::clone(&self.lock_file);
        vec![Arc::new(move || lock.close_in_child())]
    }

    fn write(&mut self, message: String) -> Result<(), SinkError> {
        lock_exclusive(self.lock_file.file()?)?;
        let write_result = self.write_locked(message);
        let unlock_result =
            File::unlock(self.lock_file.file()?).map_err(|err| SinkError::new(err.to_string()));
        write_result.and(unlock_result)
    }
}

/// Take the sidecar lock, retrying a wait interrupted by a signal.
fn lock_exclusive(lock_file: &File) -> Result<(), SinkError> {
    loop {
        match lock_file.lock() {
            Err(err) if err.kind() == ErrorKind::Interrupted => continue,
            result => return result.map_err(|err| SinkError::new(err.to_string())),
        }
    }
}

/// How often a waiting opener re-tests the sidecar lock.
const LOCK_POLL_INTERVAL: Duration = Duration::from_millis(10);

/// Take the sidecar lock, giving up after `timeout` instead of waiting
/// forever behind a holder that is stopped.
fn lock_exclusive_within(lock_file: &File, timeout: Duration) -> Result<(), SinkError> {
    use std::fs::TryLockError;

    let deadline = Instant::now() + timeout;
    loop {
        match lock_file.try_lock() {
            Err(TryLockError::WouldBlock) => {
                if Instant::now() >= deadline {
                    return Err(SinkError::new(
                        "timed out waiting for another process to release the log file lock",
                    ));
                }
                thread::sleep(LOCK_POLL_INTERVAL);
            }
            // A signal interrupted the attempt, which made no decision.
            Err(TryLockError::Error(ref err)) if err.kind() == ErrorKind::Interrupted => {}
            result => return result.map_err(|err| SinkError::new(err.to_string())),
        }
    }
}

/// `write_all` that also reports how many bytes reached the file before an error.
fn write_counted(file: &mut File, bytes: &[u8]) -> (usize, std::io::Result<()>) {
    let mut written = 0;
    while written < bytes.len() {
        match file.write(&bytes[written..]) {
            Ok(0) => return (written, Err(ErrorKind::WriteZero.into())),
            Ok(count) => written += count,
            Err(err) if err.kind() == ErrorKind::Interrupted => {}
            Err(err) => return (written, Err(err)),
        }
    }
    (written, Ok(()))
}

fn checked_file(opened: std::io::Result<File>) -> Result<File, SinkError> {
    let file = opened.map_err(|err| SinkError::new(err.to_string()))?;
    if !file
        .metadata()
        .map_err(|err| SinkError::new(err.to_string()))?
        .is_file()
    {
        return Err(SinkError::new("log and lock paths must be regular files"));
    }
    Ok(file)
}

fn open_append(path: &Path) -> Result<File, SinkError> {
    let mut options = OpenOptions::new();
    options.create(true).append(true).read(true);
    // Log files routinely carry sensitive data (that is why redaction exists),
    // so create them owner-only (0600) rather than inheriting the umask default
    // (commonly world-readable 0644). Only applies to files this call creates;
    // an existing file keeps its permissions.
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    checked_file(options.open(path))
}

fn open_lock(path: &Path) -> Result<File, SinkError> {
    let lock_path = lock_path(path);
    let mut options = OpenOptions::new();
    options.create(true).read(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    checked_file(options.open(lock_path))
}

fn lock_path(path: &Path) -> PathBuf {
    let mut name = path
        .file_name()
        .map(|value| value.to_os_string())
        .unwrap_or_default();
    name.push(".lock");
    path.with_file_name(name)
}

fn backup_path(base: &Path, index: usize) -> PathBuf {
    let mut name = base
        .file_name()
        .map(|n| n.to_os_string())
        .unwrap_or_default();
    name.push(format!(".{index}"));
    base.with_file_name(name)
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

/// Point-in-time view of native writer state.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct WorkerMetrics {
    pub enqueued: u64,
    pub dropped: u64,
    pub dequeued: u64,
    pub written: u64,
    pub sink_errors: u64,
    pub depth: usize,
    pub maxsize: usize,
    pub in_flight: usize,
    pub closed: bool,
    pub worker_done: bool,
    pub paused: bool,
}

#[derive(Default)]
struct WorkerCounters {
    enqueued: u64,
    dropped: u64,
    dequeued: u64,
    written: u64,
    sink_errors: u64,
    /// Records whose write finished, successfully or not.
    completed: u64,
}

struct WorkerState {
    queue: VecDeque<String>,
    counters: WorkerCounters,
    in_flight: usize,
    /// `completed` as of the last sink flush; a flusher waits for this to
    /// reach the count enqueued when it began.
    flushed_through: u64,
    /// Highest `completed` count a waiting flusher needs a sink flush after.
    flush_target: Option<u64>,
    closed: bool,
    worker_done: bool,
    paused: bool,
}

struct WorkerShared {
    maxsize: usize,
    state: Mutex<WorkerState>,
    available: Condvar,
    drained: Condvar,
    space: Condvar,
}

/// Private native writer skeleton for already-rendered string records.
///
/// This intentionally writes into an in-memory sink for now. It proves the
/// transport semantics we need before real stdout/file sinks are attached:
/// bounded nonblocking enqueue, background drain, flush, close, and metrics.
pub struct StringWriter {
    owner_pid: u32,
    shared: Arc<WorkerShared>,
    worker: Mutex<Option<JoinHandle<()>>>,
    memory_handle: MemorySinkHandle,
    abandoned: AtomicBool,
    fork_cleanup: Vec<Arc<dyn Fn() + Send + Sync>>,
}

thread_local! {
    static FAIL_NEXT_SPAWN: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

impl StringWriter {
    #[doc(hidden)]
    pub fn fail_next_spawn_for_test() {
        FAIL_NEXT_SPAWN.with(|flag| flag.set(true));
    }

    pub fn new(maxsize: usize) -> Result<Self, SinkError> {
        Self::with_paused(maxsize, false)
    }

    pub fn new_paused(maxsize: usize) -> Result<Self, SinkError> {
        Self::with_paused(maxsize, true)
    }

    /// Writer that drains to the process's stdout, one write per record.
    pub fn new_stdout(maxsize: usize) -> Result<Self, SinkError> {
        Self::with_sink(
            maxsize,
            false,
            Box::new(StdoutSink),
            MemorySinkHandle::default(),
        )
    }

    pub fn new_null(maxsize: usize) -> Result<Self, SinkError> {
        Self::with_sink(
            maxsize,
            false,
            Box::new(NullSink),
            MemorySinkHandle::default(),
        )
    }

    pub fn new_failing(maxsize: usize, fail_after: usize, paused: bool) -> Result<Self, SinkError> {
        let (sink, handle) = FailingSink::new(fail_after);
        Self::with_sink(maxsize, paused, Box::new(sink), handle)
    }

    /// Writer that drains to a rotating file (append mode, size-based rotation).
    pub fn new_file(
        maxsize: usize,
        path: impl Into<PathBuf>,
        max_bytes: usize,
        backup_count: usize,
    ) -> Result<Self, SinkError> {
        let sink = RotatingFileSink::new(path, max_bytes, backup_count)?;
        Self::with_sink(maxsize, false, Box::new(sink), MemorySinkHandle::default())
    }

    /// Writer that fans out to multiple sinks.
    pub fn new_multi(maxsize: usize, sinks: Vec<Box<dyn StringSink>>) -> Result<Self, SinkError> {
        Self::with_sink(
            maxsize,
            false,
            Box::new(MultiSink::new(sinks)),
            MemorySinkHandle::default(),
        )
    }

    /// Writer wrapping a caller-built sink (for PyO3-layer composition).
    pub fn with_boxed_sink(maxsize: usize, sink: Box<dyn StringSink>) -> Result<Self, SinkError> {
        Self::with_sink(maxsize, false, sink, MemorySinkHandle::default())
    }

    fn with_paused(maxsize: usize, paused: bool) -> Result<Self, SinkError> {
        let (sink, handle) = MemorySink::new();
        Self::with_sink(maxsize, paused, Box::new(sink), handle)
    }

    fn with_sink(
        maxsize: usize,
        paused: bool,
        sink: Box<dyn StringSink>,
        memory_handle: MemorySinkHandle,
    ) -> Result<Self, SinkError> {
        let shared = Arc::new(WorkerShared {
            maxsize,
            state: Mutex::new(WorkerState {
                queue: VecDeque::new(),
                counters: WorkerCounters::default(),
                in_flight: 0,
                flushed_through: 0,
                flush_target: None,
                closed: false,
                worker_done: false,
                paused,
            }),
            available: Condvar::new(),
            drained: Condvar::new(),
            space: Condvar::new(),
        });
        let fork_cleanup = sink.fork_cleanup();
        let worker_shared = Arc::clone(&shared);
        let work = move || worker_loop(worker_shared, sink);
        let worker = if FAIL_NEXT_SPAWN.with(|flag| flag.replace(false)) {
            Err(std::io::Error::other("injected writer spawn failure"))
        } else {
            thread::Builder::new()
                .name("structguru-writer".into())
                .spawn(work)
        }
        .map_err(|err| SinkError {
            message: format!("could not start native writer: {err}"),
            spawn_failure: true,
        })?;

        Ok(Self {
            owner_pid: std::process::id(),
            shared,
            worker: Mutex::new(Some(worker)),
            memory_handle,
            abandoned: AtomicBool::new(false),
            fork_cleanup,
        })
    }

    /// Neutralize this writer after a `fork()`: the background thread does not
    /// exist in the child process, so `close`/`Drop` must **not** try to join
    /// it (that would hang). After this, `close` is a no-op and `Drop` leaks
    /// the `JoinHandle` instead of detaching it: glibc reuses a dead thread's
    /// `pthread_t` for the next thread spawned in the child, so a detach could
    /// hit the replacement writer's live worker. The caller replaces the writer
    /// with a fresh one in the child.
    pub fn abandon(&self) {
        if self.owner_pid != std::process::id() {
            for cleanup in &self.fork_cleanup {
                cleanup();
            }
        }
        self.abandoned.store(true, Ordering::Release);
    }

    fn unavailable(&self) -> bool {
        self.owner_pid != std::process::id() || self.abandoned.load(Ordering::Acquire)
    }

    pub fn maxsize(&self) -> usize {
        self.shared.maxsize
    }

    pub fn try_enqueue(&self, message: String) -> Result<(), String> {
        self.try_enqueue_with_reason(message)
            .map_err(|error| match error {
                EnqueueError::Full(message) | EnqueueError::Closed(message) => message,
            })
    }

    pub fn try_enqueue_with_reason(&self, message: String) -> Result<(), EnqueueError> {
        if self.unavailable() {
            return Err(EnqueueError::Closed(message));
        }
        let mut state = self.lock_state();
        if state.closed {
            return Err(EnqueueError::Closed(message));
        }
        if self.shared.maxsize > 0 && state.queue.len() >= self.shared.maxsize {
            state.counters.dropped += 1;
            return Err(EnqueueError::Full(message));
        }

        state.queue.push_back(message);
        state.counters.enqueued += 1;
        self.shared.available.notify_one();
        Ok(())
    }

    /// Push without waiting; `Err(message)` when the queue is full or closed.
    ///
    /// Unlike [`try_enqueue`](Self::try_enqueue), a full queue is not counted
    /// as a drop: this is the fast half of a blocking enqueue, and the caller
    /// goes on to wait for space instead of giving the record up.
    pub fn enqueue_if_space(&self, message: String) -> Result<(), String> {
        if self.unavailable() {
            return Err(message);
        }
        let mut state = self.lock_state();
        if state.closed || (self.shared.maxsize > 0 && state.queue.len() >= self.shared.maxsize) {
            return Err(message);
        }
        state.queue.push_back(message);
        state.counters.enqueued += 1;
        self.shared.available.notify_one();
        Ok(())
    }

    /// Enqueue, blocking the caller until space is available (backpressure).
    ///
    /// Returns `Err` only if the writer is closed. Callers should release the
    /// GIL around this so a full queue does not freeze other Python threads.
    pub fn enqueue_blocking(&self, message: String) -> Result<(), String> {
        if self.unavailable() {
            return Err(message);
        }
        let mut state = self.lock_state();
        loop {
            if state.closed || self.unavailable() {
                return Err(message);
            }
            if self.shared.maxsize == 0 || state.queue.len() < self.shared.maxsize {
                state.queue.push_back(message);
                state.counters.enqueued += 1;
                self.shared.available.notify_one();
                return Ok(());
            }
            state = self
                .shared
                .space
                .wait(state)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
        }
    }

    /// Block until every record enqueued before this call has been written
    /// and the sink flushed.
    ///
    /// Records other threads enqueue afterwards are not waited for, so a flush
    /// under sustained load is bounded by the queue depth instead of waiting
    /// for a moment when the queue happens to be empty.
    ///
    /// With `stall`, a worker that makes no progress for that long (a sink
    /// whose write never returns) is abandoned and the number of undrained
    /// records returned; `None` waits without limit. See [`Self::close`].
    /// Abandonment discards records still queued. The write in progress may
    /// finish; the worker then stops without flushing or taking more work.
    pub fn flush(&self, stall: Option<Duration>) -> u64 {
        if self.unavailable() {
            return 0;
        }
        let mut state = self.lock_state();
        let target = state.counters.enqueued;
        if state.flushed_through >= target {
            return 0;
        }
        state.flush_target = Some(state.flush_target.map_or(target, |t| t.max(target)));
        let (mut state, drained) = self.wait_drained(state, stall, |state| {
            state.flushed_through >= target || state.worker_done
        });
        if drained {
            return 0;
        }
        self.abandon_stalled(&mut state)
    }

    /// Close the writer, waiting for the worker to drain the queue.
    ///
    /// With `stall`, a worker that makes no progress for that long is
    /// abandoned: the writer rejects new records, blocked producers are
    /// released, the stuck thread's handle is leaked (joining it would hang;
    /// [`Self::abandon`] documents why leaking is the safe detach), and the
    /// number of undrained records is returned. `None` waits without limit.
    pub fn close(&self, stall: Option<Duration>) -> u64 {
        // Abandoned (post-fork) writers have no live worker thread to drain or
        // join, and their inherited state mutex may be permanently locked — never
        // touch it. `Drop` leaks the stale JoinHandle for the same reason.
        if self.unavailable() {
            return 0;
        }
        {
            let mut state = self.lock_state();
            state.closed = true;
            self.shared.available.notify_all();
            self.shared.space.notify_all(); // wake blocked producers so they see closed
        }

        let state = self.lock_state();
        let (mut state, done) = self.wait_drained(state, stall, |state| state.worker_done);
        if !done {
            return self.abandon_stalled(&mut state);
        }
        drop(state);
        let worker = self
            .worker
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        if let Some(worker) = worker {
            let _ = worker.join();
        }
        0
    }

    /// Wait on `drained` until `done(state)`, or until the worker's completed
    /// count has not advanced for `stall` (`None`: no limit). Returns the
    /// guard and whether `done` was reached.
    fn wait_drained<'a>(
        &self,
        mut state: MutexGuard<'a, WorkerState>,
        stall: Option<Duration>,
        done: impl Fn(&WorkerState) -> bool,
    ) -> (MutexGuard<'a, WorkerState>, bool) {
        // A limit beyond the clock's range (an infinite timeout) is no limit.
        let deadline_after = |now: Instant| stall.and_then(|limit| now.checked_add(limit));
        let mut last = state.counters.completed;
        let mut deadline = deadline_after(Instant::now());
        while !done(&state) {
            match deadline {
                Some(at) => {
                    let now = Instant::now();
                    if now >= at {
                        return (state, false);
                    }
                    let (next, _) = self
                        .shared
                        .drained
                        .wait_timeout(state, at - now)
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                    state = next;
                    let current = state.counters.completed;
                    if current != last {
                        last = current;
                        deadline = deadline_after(Instant::now());
                    }
                }
                None => {
                    state = self
                        .shared
                        .drained
                        .wait(state)
                        .unwrap_or_else(|poisoned| poisoned.into_inner());
                }
            }
        }
        (state, true)
    }

    /// Give up on a worker that stopped making progress. The writer stops
    /// accepting records and every waiter is woken; the stuck thread's handle
    /// is leaked so no later close can join it. Records still queued are
    /// discarded: the count returned here already includes them, and the
    /// worker must not write them when the sink recovers. The write in
    /// progress, if any, is left to finish. Returns the undrained count.
    fn abandon_stalled(&self, state: &mut WorkerState) -> u64 {
        state.closed = true;
        state.worker_done = true;
        state.flush_target = None;
        let undrained = state.counters.enqueued - state.counters.completed;
        state.queue.clear();
        self.shared.available.notify_all();
        self.shared.drained.notify_all();
        self.shared.space.notify_all();
        // Lock order: `worker` is only ever taken while holding no state lock
        // or (here) after it, never the reverse.
        let worker = self
            .worker
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        if let Some(worker) = worker {
            std::mem::forget(worker);
        }
        undrained
    }

    pub fn resume(&self) {
        if self.unavailable() {
            return;
        }
        let mut state = self.lock_state();
        state.paused = false;
        self.shared.available.notify_all();
    }

    pub fn messages(&self) -> Vec<String> {
        if self.owner_pid != std::process::id() {
            return Vec::new();
        }
        self.memory_handle.messages()
    }

    #[cfg(test)]
    fn flush_target(&self) -> Option<u64> {
        self.lock_state().flush_target
    }

    pub fn metrics(&self) -> WorkerMetrics {
        if self.owner_pid != std::process::id() {
            return WorkerMetrics {
                maxsize: self.shared.maxsize,
                closed: true,
                worker_done: true,
                ..WorkerMetrics::default()
            };
        }
        let state = self.lock_state();
        WorkerMetrics {
            enqueued: state.counters.enqueued,
            dropped: state.counters.dropped,
            dequeued: state.counters.dequeued,
            written: state.counters.written,
            sink_errors: state.counters.sink_errors,
            depth: state.queue.len(),
            maxsize: self.shared.maxsize,
            in_flight: state.in_flight,
            closed: state.closed,
            worker_done: state.worker_done,
            paused: state.paused,
        }
    }

    fn lock_state(&self) -> MutexGuard<'_, WorkerState> {
        self.shared
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }
}

impl Drop for StringWriter {
    fn drop(&mut self) {
        if self.owner_pid != std::process::id() {
            self.abandon();
        }
        if self.unavailable() {
            // The worker died with the parent process, and glibc recycles a dead
            // thread's descriptor for the next thread the child spawns, so this
            // handle may now name the child's live worker. Joining it would hang
            // or fail, and even the detach a dropped `JoinHandle` performs would
            // make that live thread unjoinable for its own writer. Leak the
            // handle instead. `get_mut` needs no lock, which matters because a
            // vanished thread may still hold the inherited mutex.
            if let Some(worker) = self
                .worker
                .get_mut()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .take()
            {
                std::mem::forget(worker);
            }
            return;
        }
        let _ = self.close(None);
    }
}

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
        state.flush_target = None;
        self.shared.available.notify_all();
        self.shared.drained.notify_all();
        self.shared.space.notify_all();
    }
}

fn worker_loop(shared: Arc<WorkerShared>, mut sink: Box<dyn StringSink>) {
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
                    state.flush_target = None;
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
            state.flush_target = None;
            shared.drained.notify_all();
            return;
        }
        // Flush the sink when the queue is empty or a flusher's target record
        // has just completed; `in_flight` stays raised until the sink flushed.
        let should_flush = state.queue.is_empty()
            || state
                .flush_target
                .is_some_and(|target| state.counters.completed >= target);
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
            if state
                .flush_target
                .is_some_and(|target| target <= state.flushed_through)
            {
                state.flush_target = None;
            }
            state.in_flight -= 1;
            shared.drained.notify_all();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn abandoned_and_foreign_writers_bypass_inherited_state_mutexes() {
        for foreign in [false, true] {
            let mut writer = StringWriter::new_paused(0).unwrap();
            let pid = writer.owner_pid;
            if foreign {
                writer.owner_pid = pid.wrapping_add(1);
            }
            let writer = Arc::new(writer);
            let held = writer.lock_state();
            if !foreign {
                writer.abandon();
            }
            let accessor = Arc::clone(&writer);
            let (done, result) = std::sync::mpsc::channel();
            let thread = thread::spawn(move || {
                let rejected = accessor.enqueue_blocking("blocked".into()).is_err()
                    && accessor.enqueue_if_space("fast".into()).is_err()
                    && matches!(
                        accessor.try_enqueue_with_reason("drop".into()),
                        Err(EnqueueError::Closed(_))
                    );
                let safe = accessor.flush(Some(Duration::from_millis(10))) == 0
                    && accessor.close(Some(Duration::from_millis(10))) == 0;
                if foreign {
                    assert!(accessor.metrics().closed);
                    assert!(accessor.messages().is_empty());
                }
                let _ = done.send(rejected && safe);
            });
            let observed = result.recv_timeout(Duration::from_secs(1));
            // Release the injected lock and neutralization for bounded cleanup,
            // including when the regression has made the accessor block.
            drop(held);
            writer.abandoned.store(false, Ordering::Release);
            if foreign {
                // The accessor can only finish after the lock is released on
                // a broken build; its flush has a finite timeout above.
                thread.join().unwrap();
                let mut owned = Arc::try_unwrap(writer).ok().unwrap();
                owned.owner_pid = pid;
                owned.close(None);
            } else {
                writer.close(None);
                thread.join().unwrap();
            }
            assert!(observed.unwrap());
        }
    }
    use std::io::{Error, ErrorKind, Result as IoResult};

    #[test]
    fn flush_waits_for_sink_flush_and_error_accounting() {
        use std::sync::mpsc;
        use std::time::Duration;

        struct BlockingFlush {
            entered: mpsc::Sender<()>,
            release: mpsc::Receiver<()>,
            first: bool,
        }
        impl StringSink for BlockingFlush {
            fn write(&mut self, _: String) -> Result<(), SinkError> {
                Ok(())
            }
            fn flush(&mut self) -> Result<(), SinkError> {
                if !self.first {
                    return Ok(());
                }
                self.first = false;
                self.entered.send(()).unwrap();
                self.release.recv_timeout(Duration::from_secs(3)).unwrap();
                Err(SinkError::new("flush failure"))
            }
        }

        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let writer = Arc::new(
            StringWriter::with_boxed_sink(
                8,
                Box::new(BlockingFlush {
                    entered: entered_tx,
                    release: release_rx,
                    first: true,
                }),
            )
            .unwrap(),
        );
        writer.try_enqueue("record".into()).unwrap();
        entered_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        let in_flight = writer.metrics().in_flight;
        let (done_tx, done_rx) = mpsc::channel();
        let flushing = Arc::clone(&writer);
        let thread = thread::spawn(move || {
            flushing.flush(None);
            done_tx.send(()).unwrap();
        });
        let returned_early = done_rx.recv_timeout(Duration::from_millis(50)).is_ok();
        release_tx.send(()).unwrap();
        thread.join().unwrap();
        let errors = writer.metrics().sink_errors;
        writer.close(None);
        assert!(!returned_early, "flush returned before the sink finished");
        assert_eq!(in_flight, 1);
        assert_eq!(errors, 1);
    }

    #[test]
    fn flush_waits_only_for_records_enqueued_before_the_call() {
        use std::sync::mpsc;
        use std::time::Duration;

        struct GatedSink {
            tokens: mpsc::Receiver<()>,
        }
        impl StringSink for GatedSink {
            fn write(&mut self, _: String) -> Result<(), SinkError> {
                self.tokens.recv_timeout(Duration::from_secs(3)).unwrap();
                Ok(())
            }
            fn flush(&mut self) -> Result<(), SinkError> {
                Ok(())
            }
        }

        let (token_tx, token_rx) = mpsc::channel();
        let writer = Arc::new(
            StringWriter::with_boxed_sink(8, Box::new(GatedSink { tokens: token_rx })).unwrap(),
        );
        writer.try_enqueue("a".into()).unwrap();
        writer.try_enqueue("b".into()).unwrap();
        let (done_tx, done_rx) = mpsc::channel();
        let flushing = Arc::clone(&writer);
        let thread = thread::spawn(move || {
            flushing.flush(None);
            done_tx.send(()).unwrap();
        });
        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while writer.flush_target() != Some(2) {
            assert!(
                std::time::Instant::now() < deadline,
                "flush never registered"
            );
            thread::sleep(Duration::from_millis(1));
        }
        // Enqueued after the flush began: the flusher must not wait for it.
        writer.try_enqueue("c".into()).unwrap();
        token_tx.send(()).unwrap();
        token_tx.send(()).unwrap();
        let returned = done_rx.recv_timeout(Duration::from_secs(2)).is_ok();
        let metrics = writer.metrics();
        token_tx.send(()).unwrap();
        thread.join().unwrap();
        writer.close(None);
        assert!(
            returned,
            "flush waited for a record enqueued after it began"
        );
        assert_eq!(metrics.written, 2);
        assert_eq!(metrics.enqueued, 3);
    }

    /// A sink whose `write` panics kills the worker thread. The exit guard
    /// must still mark the worker done, so `flush` and `close` return instead
    /// of waiting on the dead thread, and producers are rejected instead of
    /// queueing into a void.
    #[test]
    fn panicking_sink_marks_worker_done_and_unblocks_flush_and_close() {
        use std::time::{Duration, Instant};

        struct PanicSink;
        impl StringSink for PanicSink {
            fn write(&mut self, _: String) -> Result<(), SinkError> {
                panic!("test sink write panicked");
            }
        }

        let writer = StringWriter::with_boxed_sink(8, Box::new(PanicSink)).unwrap();
        writer.try_enqueue("record".into()).unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !writer.metrics().worker_done {
            assert!(Instant::now() < deadline, "worker panic never surfaced");
            thread::sleep(Duration::from_millis(1));
        }
        // Must return at once: the guard set worker_done and notified drained.
        assert_eq!(writer.flush(None), 0);
        assert_eq!(
            writer.try_enqueue("late".into()),
            Err("late".into()),
            "a dead worker's writer must reject new records"
        );
        let metrics = writer.metrics();
        assert!(metrics.closed);
        assert_eq!(metrics.sink_errors, 1, "the panicked write is a sink error");
        // close() joins the dead thread, which must not hang either.
        assert_eq!(writer.close(None), 0);
    }

    /// A sink whose `write` never returns must not hang `flush` past the
    /// stall bound: the flush gives up, abandons the writer, and reports the
    /// undrained record; a later `close` returns immediately because the
    /// stuck thread's handle was already leaked.
    #[test]
    fn flush_abandons_a_stalled_sink_within_the_bound() {
        use std::sync::mpsc;
        use std::time::{Duration, Instant};

        struct StuckSink {
            entered: mpsc::Sender<()>,
        }
        impl StringSink for StuckSink {
            fn write(&mut self, _: String) -> Result<(), SinkError> {
                let _ = self.entered.send(());
                loop {
                    thread::park();
                }
            }
        }

        let (entered_tx, entered_rx) = mpsc::channel();
        let writer = StringWriter::with_boxed_sink(
            8,
            Box::new(StuckSink {
                entered: entered_tx,
            }),
        )
        .unwrap();
        writer.try_enqueue("record".into()).unwrap();
        entered_rx.recv_timeout(Duration::from_secs(2)).unwrap();

        let began = Instant::now();
        let abandoned = writer.flush(Some(Duration::from_millis(100)));
        assert_eq!(abandoned, 1, "the undrained record must be reported");
        assert!(
            began.elapsed() < Duration::from_secs(2),
            "flush hung on the stalled sink"
        );
        let metrics = writer.metrics();
        assert!(metrics.worker_done);
        assert!(metrics.closed);
        // The stalled thread's handle was leaked, so close cannot join it.
        let began = Instant::now();
        assert_eq!(writer.close(Some(Duration::from_millis(100))), 0);
        assert!(
            began.elapsed() < Duration::from_secs(2),
            "close hung on the stalled sink"
        );
        // Dropping the writer must not join the leaked thread either.
        drop(writer);
    }

    /// Records still queued at abandonment are not written when the sink
    /// recovers. The worker finishes the write it is inside, then stops
    /// without flushing.
    #[test]
    fn abandoned_worker_discards_queued_records_and_stops() {
        use std::sync::mpsc;

        struct RecoverableSink {
            entered: mpsc::Sender<()>,
            release: mpsc::Receiver<()>,
            continued: mpsc::Sender<&'static str>,
            written: Arc<Mutex<Vec<String>>>,
            blocked: bool,
        }
        impl StringSink for RecoverableSink {
            fn write(&mut self, message: String) -> Result<(), SinkError> {
                if !self.blocked {
                    self.blocked = true;
                    self.written
                        .lock()
                        .unwrap_or_else(|poisoned| poisoned.into_inner())
                        .push(message);
                    let _ = self.entered.send(());
                    self.release
                        .recv_timeout(Duration::from_secs(3))
                        .expect("the test releases the stalled write");
                    return Ok(());
                }
                self.written
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner())
                    .push(message);
                let _ = self.continued.send("write");
                Ok(())
            }

            fn flush(&mut self) -> Result<(), SinkError> {
                let _ = self.continued.send("flush");
                Ok(())
            }
        }

        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let (continued_tx, continued_rx) = mpsc::channel();
        let written = Arc::new(Mutex::new(Vec::new()));
        let writer = StringWriter::with_boxed_sink(
            8,
            Box::new(RecoverableSink {
                entered: entered_tx,
                release: release_rx,
                continued: continued_tx,
                written: Arc::clone(&written),
                blocked: false,
            }),
        )
        .unwrap();
        writer.try_enqueue("first".into()).unwrap();
        writer.try_enqueue("second".into()).unwrap();
        writer.try_enqueue("third".into()).unwrap();
        entered_rx
            .recv_timeout(Duration::from_secs(2))
            .expect("the worker never entered the stalled write");

        let abandoned = writer.flush(Some(Duration::from_millis(100)));
        assert_eq!(abandoned, 3, "in-flight and queued records are undrained");
        let mid = writer.metrics();
        assert_eq!(mid.depth, 0, "the queue is discarded at abandonment");
        assert_eq!(mid.dequeued, 1);
        assert_eq!(mid.written, 0, "the stalled write has not returned");

        release_tx.send(()).unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        while writer.metrics().written < 1 {
            assert!(
                Instant::now() < deadline,
                "the in-flight write never finished"
            );
            thread::sleep(Duration::from_millis(1));
        }
        let continued = continued_rx.recv_timeout(Duration::from_millis(150));
        let metrics = writer.metrics();
        let messages = written
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone();
        assert!(
            continued.is_err(),
            "the worker kept going after abandonment: {continued:?}"
        );
        assert_eq!(messages, vec!["first".to_owned()]);
        assert_eq!(metrics.written, 1);
        assert_eq!(metrics.dequeued, 1);
        assert_eq!(metrics.depth, 0);
        assert!(metrics.worker_done);
        assert_eq!(writer.close(Some(Duration::from_millis(100))), 0);
    }

    /// `close` itself is bounded: with a stalled sink it abandons the worker,
    /// leaks the handle, and returns the undrained count instead of joining
    /// forever.
    #[test]
    fn close_abandons_a_stalled_sink_within_the_bound() {
        use std::sync::mpsc;
        use std::time::{Duration, Instant};

        struct StuckSink {
            entered: mpsc::Sender<()>,
        }
        impl StringSink for StuckSink {
            fn write(&mut self, _: String) -> Result<(), SinkError> {
                let _ = self.entered.send(());
                loop {
                    thread::park();
                }
            }
        }

        let (entered_tx, entered_rx) = mpsc::channel();
        let writer = StringWriter::with_boxed_sink(
            8,
            Box::new(StuckSink {
                entered: entered_tx,
            }),
        )
        .unwrap();
        writer.try_enqueue("record".into()).unwrap();
        entered_rx.recv_timeout(Duration::from_secs(2)).unwrap();

        let began = Instant::now();
        let abandoned = writer.close(Some(Duration::from_millis(100)));
        assert_eq!(abandoned, 1, "the undrained record must be reported");
        assert!(
            began.elapsed() < Duration::from_secs(2),
            "close hung on the stalled sink"
        );
        let metrics = writer.metrics();
        assert!(metrics.worker_done);
        assert!(metrics.closed);
        // Idempotent, and never joins the leaked thread.
        assert_eq!(writer.close(Some(Duration::from_millis(100))), 0);
        drop(writer);
    }

    /// A bounded flush on a worker that keeps making progress waits for the
    /// records it targeted: the stall deadline resets on every completion.
    #[test]
    fn bounded_flush_waits_while_the_worker_progresses() {
        use std::time::{Duration, Instant};

        struct SlowSink;
        impl StringSink for SlowSink {
            fn write(&mut self, _: String) -> Result<(), SinkError> {
                thread::sleep(Duration::from_millis(60));
                Ok(())
            }
        }

        let writer = StringWriter::with_boxed_sink(8, Box::new(SlowSink)).unwrap();
        for i in 0..3 {
            writer.try_enqueue(format!("record {i}")).unwrap();
        }
        // Each write takes 60ms; the bound is 150ms of *no progress*, so the
        // ~180ms total drain must complete without abandonment.
        let began = Instant::now();
        assert_eq!(writer.flush(Some(Duration::from_millis(150))), 0);
        assert!(began.elapsed() >= Duration::from_millis(150));
        assert_eq!(writer.metrics().written, 3);
        assert_eq!(writer.close(None), 0);
    }

    #[derive(Clone, Default)]
    struct SharedWriter {
        contents: Arc<Mutex<Vec<u8>>>,
        fail_writes_after: Option<usize>,
        writes: Arc<Mutex<usize>>,
    }

    impl SharedWriter {
        fn contents(&self) -> Vec<u8> {
            self.contents
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .clone()
        }

        fn fail_writes_after(mut self, fail_writes_after: usize) -> Self {
            self.fail_writes_after = Some(fail_writes_after);
            self
        }
    }

    impl Write for SharedWriter {
        fn write(&mut self, bytes: &[u8]) -> IoResult<usize> {
            let mut writes = self
                .writes
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if self.fail_writes_after.is_some_and(|limit| *writes >= limit) {
                *writes += 1;
                return Err(Error::new(ErrorKind::BrokenPipe, "test writer failed"));
            }

            *writes += 1;
            self.contents
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .extend_from_slice(bytes);
            Ok(bytes.len())
        }

        fn flush(&mut self) -> IoResult<()> {
            Ok(())
        }
    }

    #[test]
    fn enqueue_if_space_never_counts_a_drop() {
        let writer = StringWriter::new_paused(1).unwrap();
        assert!(writer.enqueue_if_space("first".to_owned()).is_ok());
        let rejected = writer.enqueue_if_space("second".to_owned());
        assert_eq!(rejected, Err("second".to_owned()));
        let metrics = writer.metrics();
        assert_eq!(metrics.enqueued, 1);
        assert_eq!(metrics.dropped, 0, "a full queue is not a drop here");
        writer.resume();
        writer.flush(None);
        writer.close(None);
    }

    #[test]
    fn enqueue_reports_full_and_closed_at_the_queue_boundary() {
        let writer = StringWriter::new_paused(1).unwrap();
        assert_eq!(writer.try_enqueue_with_reason("accepted".into()), Ok(()));
        assert_eq!(
            writer.try_enqueue_with_reason("overflow".into()),
            Err(EnqueueError::Full("overflow".into()))
        );
        writer.close(None);
        assert_eq!(
            writer.try_enqueue_with_reason("retired".into()),
            Err(EnqueueError::Closed("retired".into()))
        );
        assert_eq!(writer.metrics().dropped, 1);
        assert_eq!(writer.metrics().written, 1);
    }

    #[test]
    fn writer_drains_messages_in_order() {
        let writer = StringWriter::new(0).unwrap();

        assert_eq!(writer.try_enqueue("first".to_owned()), Ok(()));
        assert_eq!(writer.try_enqueue("second".to_owned()), Ok(()));
        writer.flush(None);

        assert_eq!(writer.messages(), vec!["first", "second"]);
        let metrics = writer.metrics();
        assert_eq!(metrics.enqueued, 2);
        assert_eq!(metrics.dequeued, 2);
        assert_eq!(metrics.written, 2);
        assert_eq!(metrics.sink_errors, 0);
        assert_eq!(metrics.depth, 0);
    }

    #[test]
    fn blocking_enqueue_applies_backpressure_without_dropping() {
        let writer = StringWriter::new(2).unwrap(); // small bounded queue
        for i in 0..50 {
            writer.enqueue_blocking(format!("m{i}")).unwrap();
        }
        writer.flush(None);
        let metrics = writer.metrics();
        assert_eq!(metrics.enqueued, 50);
        assert_eq!(metrics.dropped, 0);
        assert_eq!(metrics.written, 50);
    }

    #[test]
    fn bounded_writer_drops_when_full() {
        let writer = StringWriter::new_paused(1).unwrap();

        assert_eq!(writer.try_enqueue("kept".to_owned()), Ok(()));
        assert_eq!(
            writer.try_enqueue("dropped".to_owned()),
            Err("dropped".to_owned())
        );

        let metrics = writer.metrics();
        assert_eq!(metrics.enqueued, 1);
        assert_eq!(metrics.dropped, 1);
        assert_eq!(metrics.depth, 1);

        writer.close(None);
        assert_eq!(writer.messages(), vec!["kept"]);
    }

    #[test]
    fn abandoned_writer_close_is_a_noop() {
        let writer = StringWriter::new(0).unwrap();
        writer.try_enqueue("x".to_owned()).unwrap();
        writer.abandon();
        // close() must not touch the state mutex or join the worker thread.
        writer.close(None);
        let metrics = writer.metrics();
        assert!(!metrics.closed, "abandoned close must not mark closed");
        // Drop at end of scope must also be a no-op (detaches, never joins).
    }

    #[test]
    fn close_is_idempotent_and_rejects_new_messages() {
        let writer = StringWriter::new(0).unwrap();

        assert_eq!(writer.try_enqueue("before close".to_owned()), Ok(()));
        writer.close(None);
        writer.close(None);

        assert_eq!(
            writer.try_enqueue("after close".to_owned()),
            Err("after close".to_owned()),
        );
        assert_eq!(writer.messages(), vec!["before close"]);
        let metrics = writer.metrics();
        assert!(metrics.closed);
        assert!(metrics.worker_done);
    }

    /// After `fork()`, glibc hands the dead parent worker's `pthread_t` to the
    /// next thread the child spawns. Dropping the abandoned parent writer must
    /// therefore neither join nor detach its handle: a detach would make the
    /// child's live worker unjoinable, and the child's own `close` would panic
    /// with `EINVAL`. macOS never recycles descriptors, so without the fix this
    /// only fails on Linux.
    #[cfg(unix)]
    #[test]
    fn abandoned_writer_drop_leaves_child_workers_joinable() {
        use std::time::{Duration, Instant};

        unsafe extern "C" {
            fn fork() -> i32;
            fn waitpid(pid: i32, status: *mut i32, options: i32) -> i32;
            fn kill(pid: i32, signal: i32) -> i32;
            fn _exit(status: i32) -> !;
        }
        const WNOHANG: i32 = 1;
        const SIGKILL: i32 = 9;

        let parent = StringWriter::new_null(8).unwrap();
        assert_eq!(parent.try_enqueue("parent".to_owned()), Ok(()));
        parent.flush(None);

        // SAFETY: the child touches only this writer (abandon, then drop), spawns
        // fresh workers, and leaves through `_exit` without running destructors.
        let pid = unsafe { fork() };
        assert!(pid >= 0, "fork failed");
        if pid == 0 {
            parent.abandon();
            // Enough fresh workers to reuse every thread descriptor the parent
            // left behind, so one of them inherits the dead worker's identity.
            let children: Vec<StringWriter> = (0..64)
                .map(|_| StringWriter::new_null(8).unwrap())
                .collect();
            drop(parent);
            let closed = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                for child in &children {
                    assert_eq!(child.try_enqueue("child".to_owned()), Ok(()));
                    child.flush(None);
                    child.close(None);
                }
            }));
            // SAFETY: `_exit` skips destructors and atexit handlers, which is
            // exactly what a forked test child wants.
            unsafe { _exit(i32::from(closed.is_err())) }
        }

        let deadline = Instant::now() + Duration::from_secs(10);
        let mut status = 0;
        loop {
            // SAFETY: non-blocking wait on the child forked above.
            let waited = unsafe { waitpid(pid, &mut status, WNOHANG) };
            if waited == pid {
                break;
            }
            assert_eq!(waited, 0, "waitpid failed");
            if Instant::now() >= deadline {
                // SAFETY: reap the hung child so it does not outlive the test.
                unsafe {
                    kill(pid, SIGKILL);
                    waitpid(pid, &mut status, 0);
                }
                panic!("forked child hung while closing its writers");
            }
            thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(
            status, 0,
            "child failed to close its writers (wait status {status:#x})"
        );
    }

    #[test]
    fn sink_errors_are_counted_without_stopping_worker() {
        let writer = StringWriter::new_failing(0, 1, false).unwrap();

        assert_eq!(writer.try_enqueue("first".to_owned()), Ok(()));
        assert_eq!(writer.try_enqueue("second".to_owned()), Ok(()));
        assert_eq!(writer.try_enqueue("third".to_owned()), Ok(()));
        writer.flush(None);

        assert_eq!(writer.messages(), vec!["first"]);
        let metrics = writer.metrics();
        assert_eq!(metrics.enqueued, 3);
        assert_eq!(metrics.dequeued, 3);
        assert_eq!(metrics.written, 1);
        assert_eq!(metrics.sink_errors, 2);
        assert_eq!(metrics.depth, 0);
    }

    #[test]
    fn write_sink_writes_exact_message_bytes() {
        let output = SharedWriter::default();
        let writer = StringWriter::with_sink(
            0,
            false,
            Box::new(WriteSink::new(output.clone())),
            MemorySinkHandle::default(),
        )
        .unwrap();

        assert_eq!(writer.try_enqueue("first\n".to_owned()), Ok(()));
        assert_eq!(writer.try_enqueue("second".to_owned()), Ok(()));
        writer.flush(None);

        assert_eq!(output.contents(), b"first\nsecond");
        let metrics = writer.metrics();
        assert_eq!(metrics.enqueued, 2);
        assert_eq!(metrics.dequeued, 2);
        assert_eq!(metrics.written, 2);
        assert_eq!(metrics.sink_errors, 0);
    }

    #[test]
    fn write_sink_errors_are_counted_without_stopping_worker() {
        let output = SharedWriter::default().fail_writes_after(1);
        let writer = StringWriter::with_sink(
            0,
            false,
            Box::new(WriteSink::new(output.clone())),
            MemorySinkHandle::default(),
        )
        .unwrap();

        assert_eq!(writer.try_enqueue("first".to_owned()), Ok(()));
        assert_eq!(writer.try_enqueue("second".to_owned()), Ok(()));
        assert_eq!(writer.try_enqueue("third".to_owned()), Ok(()));
        writer.flush(None);

        assert_eq!(output.contents(), b"first");
        let metrics = writer.metrics();
        assert_eq!(metrics.enqueued, 3);
        assert_eq!(metrics.dequeued, 3);
        assert_eq!(metrics.written, 1);
        assert_eq!(metrics.sink_errors, 2);
        assert_eq!(metrics.depth, 0);
    }

    // -- rotating file sink --------------------------------------------------

    fn temp_log_path(name: &str) -> PathBuf {
        let mut p = std::env::temp_dir();
        p.push(format!("structguru-test-{}-{name}", std::process::id()));
        // Clean any leftovers from a prior run.
        for i in 0..=6 {
            let _ = std::fs::remove_file(backup_path(&p, i));
        }
        p
    }

    fn cleanup(path: &Path) {
        let _ = std::fs::remove_file(path);
        for i in 0..=6 {
            let _ = std::fs::remove_file(backup_path(path, i));
        }
        let _ = std::fs::remove_file(lock_path(path));
    }

    #[test]
    fn rotating_file_writes_and_rotates_at_threshold() {
        let path = temp_log_path("rotate-basic");
        // Each write is 10 bytes; rotate after 25.
        let mut sink = RotatingFileSink::new(&path, 25, 3).unwrap();
        sink.write("0123456789".to_owned()).unwrap(); // 10 bytes, no rotate
        sink.flush().unwrap();
        assert!(!backup_path(&path, 1).exists());
        sink.write("0123456789".to_owned()).unwrap(); // 20 bytes, no rotate
        sink.write("0123456789".to_owned()).unwrap(); // 30 bytes → rotate
        sink.flush().unwrap();
        assert!(
            backup_path(&path, 1).exists(),
            ".1 should exist after rotation"
        );
        cleanup(&path);
    }

    #[test]
    fn rotating_file_shifts_backups_and_drops_oldest() {
        let path = temp_log_path("rotate-shift");
        let mut sink = RotatingFileSink::new(&path, 10, 2).unwrap();
        // Each write is 10 bytes → rotate every write.
        for _ in 0..4 {
            sink.write("0123456789".to_owned()).unwrap();
        }
        sink.flush().unwrap();
        assert!(backup_path(&path, 1).exists(), ".1 exists");
        assert!(backup_path(&path, 2).exists(), ".2 exists");
        assert!(
            !backup_path(&path, 3).exists(),
            ".3 dropped (backup_count=2)"
        );
        cleanup(&path);
    }

    #[test]
    fn rotating_file_max_bytes_zero_never_rotates() {
        let path = temp_log_path("rotate-none");
        let mut sink = RotatingFileSink::new(&path, 0, 5).unwrap();
        for _ in 0..20 {
            sink.write("data-line\n".to_owned()).unwrap();
        }
        sink.flush().unwrap();
        assert!(
            !backup_path(&path, 1).exists(),
            "no rotation when max_bytes=0"
        );
        cleanup(&path);
    }

    #[test]
    fn rotating_file_reopens_after_rotation() {
        let path = temp_log_path("rotate-reopen");
        let mut sink = RotatingFileSink::new(&path, 10, 3).unwrap();
        sink.write("0123456789".to_owned()).unwrap(); // rotate
        sink.write("after".to_owned()).unwrap(); // lands in fresh active file
        sink.flush().unwrap();

        let active = std::fs::read_to_string(&path).unwrap();
        assert!(
            active.contains("after"),
            "post-rotation write in active file"
        );
        assert!(
            !active.contains("0123456789"),
            "rotated content moved to .1"
        );
        cleanup(&path);
    }

    #[test]
    fn rotating_file_recovers_when_active_handle_is_missing() {
        // Reproduces the post-failed-rotation state directly: `rotate()` took
        // the handle and could not reopen it. write()/flush() previously
        // panicked here (`.expect()`), killing the worker thread and hanging
        // every logging caller; they must now recover instead.
        let path = temp_log_path("rotate-missing-handle");
        let mut sink = RotatingFileSink::new(&path, 0, 0).unwrap();
        sink.write("before".to_owned()).unwrap();
        sink.file = None; // emulate a rotation that could not reopen the file
        sink.flush().unwrap(); // must not panic
        sink.write("after".to_owned()).unwrap(); // must reopen and succeed
        sink.flush().unwrap();

        let contents = std::fs::read_to_string(&path).unwrap();
        assert!(contents.contains("before"));
        assert!(contents.contains("after"));
        cleanup(&path);
    }

    #[test]
    fn rotating_file_stays_usable_after_failed_rotation() {
        // A rotation whose backup shuffle fails (here: the .1 slot is occupied
        // by a directory, so remove_file/rename errors) must surface a sink
        // error yet leave the sink writable — not panic, not lose its handle.
        let path = temp_log_path("rotate-failed");
        let mut sink = RotatingFileSink::new(&path, 10, 1).unwrap();
        sink.write("0123456789".to_owned()).unwrap(); // 10 bytes on disk
        sink.flush().unwrap();

        let first = backup_path(&path, 1);
        std::fs::create_dir_all(&first).unwrap();
        std::fs::write(first.join("blocker"), b"x").unwrap();

        // Crosses the threshold → rotate() runs and its shuffle fails.
        let rotate_failed = sink.write("0123456789".to_owned());
        assert!(
            rotate_failed.is_err(),
            "failed rotation surfaces as a sink error, not a panic"
        );

        // Clear the blocker; the sink recovers on the next write.
        std::fs::remove_dir_all(&first).unwrap();
        let recovered = sink.write("tail".to_owned());
        assert!(
            recovered.is_ok(),
            "sink remains usable after a failed rotation"
        );
        sink.flush().unwrap();
        cleanup(&path);
    }

    #[cfg(unix)]
    #[test]
    fn rotating_file_created_owner_only() {
        use std::os::unix::fs::PermissionsExt;
        let path = temp_log_path("rotate-perms");
        let mut sink = RotatingFileSink::new(&path, 0, 0).unwrap();
        sink.write("secret".to_owned()).unwrap();
        sink.flush().unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600, "log files are created owner-only");
        cleanup(&path);
    }

    #[test]
    fn rotating_file_accounts_for_existing_bytes() {
        let path = temp_log_path("rotate-existing");
        std::fs::write(&path, "existing").unwrap();
        let mut sink = RotatingFileSink::new(&path, 10, 2).unwrap();
        sink.write("new".to_owned()).unwrap();
        sink.flush().unwrap();

        assert_eq!(
            std::fs::read_to_string(backup_path(&path, 1)).unwrap(),
            "existing"
        );
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "new");
        cleanup(&path);
    }

    #[test]
    fn rotating_file_coordinates_multiple_writers() {
        let path = temp_log_path("rotate-multiple-writers");
        let mut first = RotatingFileSink::new(&path, 10, 2).unwrap();
        let mut second = RotatingFileSink::new(&path, 10, 2).unwrap();

        first.write("123456789".to_owned()).unwrap();
        // The second sink was opened while the file was empty. It must refresh
        // the shared size under the process lock and rotate before this write.
        second.write("second".to_owned()).unwrap();

        assert_eq!(std::fs::read_to_string(&path).unwrap(), "second");
        assert_eq!(
            std::fs::read_to_string(backup_path(&path, 1)).unwrap(),
            "123456789"
        );
        cleanup(&path);
    }

    #[test]
    fn rotating_file_follows_rotation_by_another_writer() {
        // A writer still holding the pre-rotation handle must notice that the
        // path now names a fresh file and reopen it, instead of appending to
        // the backup through its stale handle.
        let path = temp_log_path("rotate-follow-external");
        let mut first = RotatingFileSink::new(&path, 10, 2).unwrap();
        let mut second = RotatingFileSink::new(&path, 10, 2).unwrap();

        first.write("123456789".to_owned()).unwrap();
        second.write("AB".to_owned()).unwrap(); // crosses 10 bytes: rotates
        first.write("cd".to_owned()).unwrap(); // must land in the new active file

        assert_eq!(std::fs::read_to_string(&path).unwrap(), "AB\ncd");
        assert_eq!(
            std::fs::read_to_string(backup_path(&path, 1)).unwrap(),
            "123456789"
        );
        cleanup(&path);
    }

    #[test]
    fn shared_partial_record_is_separated_after_append_and_reopen() {
        let path = temp_log_path("shared-partial");
        let mut first = RotatingFileSink::new(&path, 0, 0).unwrap();
        let mut second = RotatingFileSink::new(&path, 0, 0).unwrap();
        first.write("{\"record\":1}\n".into()).unwrap();
        // Simulate a short write followed by an I/O error in the other writer.
        first
            .file
            .as_mut()
            .unwrap()
            .write_all(b"{\"record\":")
            .unwrap();
        second.write("{\"record\":2}\n".into()).unwrap();
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            "{\"record\":1}\n{\"record\":\n{\"record\":2}\n"
        );
        // Opening on an existing partial line must recover shared state too.
        first.file.as_mut().unwrap().write_all(b"partial").unwrap();
        let mut reopened = RotatingFileSink::new(&path, 0, 0).unwrap();
        reopened.write("next\n".into()).unwrap();
        assert!(
            fs::read_to_string(&path)
                .unwrap()
                .ends_with("partial\nnext\n")
        );
        cleanup(&path);
    }

    #[cfg(unix)]
    #[test]
    fn file_and_sidecar_reject_symlinks_and_non_regular_files() {
        use std::os::unix::fs::symlink;
        let path = temp_log_path("nofollow");
        let target = temp_log_path("nofollow-target");
        fs::write(&target, "unchanged").unwrap();
        symlink(&target, &path).unwrap();
        assert!(RotatingFileSink::new(&path, 0, 0).is_err());
        fs::remove_file(&path).unwrap();
        // The same validation is required on every active-file reopen.
        let mut sink = RotatingFileSink::new(&path, 0, 0).unwrap();
        fs::remove_file(&path).unwrap();
        symlink(&target, &path).unwrap();
        assert!(sink.write("must not reach target\n".into()).is_err());
        drop(sink);
        cleanup(&path);
        symlink(&target, lock_path(&path)).unwrap();
        assert!(RotatingFileSink::new(&path, 0, 0).is_err());
        assert_eq!(fs::read_to_string(&target).unwrap(), "unchanged");
        cleanup(&path);
        cleanup(&target);
        use std::ffi::CString;
        use std::os::unix::ffi::OsStrExt;
        let name = CString::new(path.as_os_str().as_bytes()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0);
        assert!(RotatingFileSink::new(&path, 0, 0).is_err());
        cleanup(&path);
    }

    #[test]
    fn writer_spawn_failure_is_fallible_and_next_attempt_recovers() {
        StringWriter::fail_next_spawn_for_test();
        let failure = StringWriter::new(4).err().expect("spawn should fail");
        assert!(failure.is_spawn_failure());
        let writer = StringWriter::new(4).unwrap();
        writer.try_enqueue("recovered".into()).unwrap();
        writer.flush(None);
        assert_eq!(writer.messages(), vec!["recovered"]);
    }

    #[cfg(unix)]
    #[test]
    fn child_rebuilds_file_writer_after_parent_exits_with_sidecar_locked() {
        use std::os::unix::net::UnixStream;
        let path = temp_log_path("fork-held-sidecar");
        let (mut monitor, mut report) = UnixStream::pair().unwrap();
        monitor
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        // Isolate the locking parent: it must exit without unlocking. The
        // test harness never owns its descriptor, only the grandchild inherits it.
        // SAFETY: child code never uses an inherited writer mutex or handle.
        let parent = unsafe { libc::fork() };
        assert!(parent >= 0);
        if parent == 0 {
            drop(monitor);
            let sink = RotatingFileSink::new(&path, 0, 0).unwrap();
            File::lock(&sink.lock_file.file).unwrap();
            let writer = StringWriter::with_boxed_sink(4, Box::new(sink)).unwrap();
            // SAFETY: as above; only the child-side abandon hook is used.
            let child = unsafe { libc::fork() };
            if child > 0 {
                report.write_all(&child.to_ne_bytes()).unwrap();
                // No unlock or Rust destructors: simulate abrupt parent exit.
                unsafe { libc::_exit(0) };
            }
            if child == 0 {
                writer.abandon();
                // Closing the inherited descriptor must also be idempotent.
                writer.abandon();
                let replacement = StringWriter::new_file(4, &path, 0, 0).unwrap();
                replacement.try_enqueue("child recovered\n".into()).unwrap();
                replacement.close(None);
                report.write_all(b"x").unwrap();
                unsafe { libc::_exit(0) };
            }
            unsafe { libc::_exit(1) };
        }
        drop(report);
        let mut pid = [0; size_of::<libc::pid_t>()];
        monitor.read_exact(&mut pid).unwrap();
        let child = libc::pid_t::from_ne_bytes(pid);
        let mut status = 0;
        unsafe { libc::waitpid(parent, &mut status, 0) };
        assert_eq!(status, 0);
        let mut outcome = [0];
        let result = monitor.read_exact(&mut outcome);
        if result.is_err() {
            unsafe { libc::kill(child, libc::SIGKILL) };
        }
        assert!(
            result.is_ok(),
            "child blocked on inherited lock: {result:?}"
        );
        assert_eq!(&outcome, b"x");
        assert_eq!(fs::read_to_string(&path).unwrap(), "child recovered\n");
        cleanup(&path);
    }

    #[cfg(windows)]
    #[test]
    fn rotating_file_closes_active_handle_before_windows_rename() {
        let path = temp_log_path("rotate-windows-handle");
        let mut sink = RotatingFileSink::new(&path, 8, 1).unwrap();
        sink.write("first".to_owned()).unwrap();
        sink.write("second".to_owned()).unwrap();
        sink.flush().unwrap();

        assert_eq!(
            std::fs::read_to_string(backup_path(&path, 1)).unwrap(),
            "first"
        );
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "second");
        cleanup(&path);
    }

    // -- multi sink ----------------------------------------------------------

    #[test]
    fn multi_sink_fans_out_to_all_sinks() {
        let (a, ha) = MemorySink::new();
        let (b, hb) = MemorySink::new();
        let mut multi = MultiSink::new(vec![Box::new(a), Box::new(b)]);
        multi.write("hello".to_owned()).unwrap();

        assert_eq!(ha.messages(), vec!["hello".to_owned()]);
        assert_eq!(hb.messages(), vec!["hello".to_owned()]);
    }

    #[test]
    fn multi_sink_continues_if_one_sink_fails() {
        let (failing, _hf) = FailingSink::new(0); // fails immediately
        let (mem, hm) = MemorySink::new();
        let mut multi = MultiSink::new(vec![Box::new(failing), Box::new(mem)]);
        let result = multi.write("survives".to_owned()).unwrap();

        assert_eq!(result, ());
        assert_eq!(hm.messages(), vec!["survives".to_owned()]);
    }

    #[test]
    fn multi_sink_errors_only_when_all_fail() {
        let (a, _) = FailingSink::new(0);
        let (b, _) = FailingSink::new(0);
        let mut multi = MultiSink::new(vec![Box::new(a), Box::new(b)]);
        let result = multi.write("nothing".to_owned());
        assert!(result.is_err(), "Err when every child fails");
    }

    #[test]
    fn worker_counts_nested_partial_sink_failures_without_losing_successes() {
        let (a, _) = FailingSink::new(0);
        let (b, _) = FailingSink::new(0);
        let (memory, handle) = MemorySink::new();
        let inner = MultiSink::new(vec![Box::new(a), Box::new(memory)]);
        let outer = MultiSink::new(vec![Box::new(inner), Box::new(b)]);
        let writer = StringWriter::with_boxed_sink(8, Box::new(outer)).unwrap();
        writer.enqueue_blocking("survives".to_owned()).unwrap();
        writer.close(None);
        assert_eq!(handle.messages(), vec!["survives"]);
        assert_eq!(writer.metrics().written, 1);
        assert_eq!(writer.metrics().sink_errors, 2);
    }

    #[test]
    fn multi_sink_counts_flush_failures_without_double_counting() {
        struct FlushFailure;
        impl StringSink for FlushFailure {
            fn write(&mut self, _: String) -> Result<(), SinkError> {
                Ok(())
            }
            fn flush(&mut self) -> Result<(), SinkError> {
                Err(SinkError::new("flush failed"))
            }
        }
        let mut sink = MultiSink::new(vec![Box::new(FlushFailure), Box::new(FlushFailure)]);
        assert!(sink.flush().is_err());
        assert_eq!(sink.take_errors(), 2);
        assert_eq!(sink.take_errors(), 0);
    }
}
