//! Coordinated file rotation and sidecar lock ownership.
use super::{SinkError, StringSink};
use std::fs::{self, File, OpenOptions};
use std::io::{ErrorKind, Read, Seek, SeekFrom, Write};
use std::mem::ManuallyDrop;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread;
use std::time::{Duration, Instant};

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

#[cfg(test)]
mod tests {
    #[cfg(unix)]
    use super::super::StringWriter;
    use super::*;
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
}
