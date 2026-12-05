//! Exclusive build lock with stale detection.

use std::fs::{File, OpenOptions};
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime};

const LOCK_NAME: &str = ".build.lock";
const STALE_SECONDS: u64 = 600;

pub struct BuildLock {
    path: PathBuf,
    _file: File,
}

impl BuildLock {
    /// Acquire an exclusive lock, waiting briefly when held.
    ///
    /// # Errors
    ///
    /// Returns an error when the lock cannot be acquired.
    pub fn acquire(dir: &Path) -> Result<Self, String> {
        let path = dir.join(LOCK_NAME);
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let deadline = SystemTime::now() + Duration::from_secs(5);
        loop {
            match OpenOptions::new().write(true).create_new(true).open(&path) {
                Ok(mut file) => {
                    let _ = writeln!(file, "{}", std::process::id());
                    return Ok(Self { path, _file: file });
                }
                Err(err) if lock_held(&err) && SystemTime::now() < deadline => {
                    if lock_stale(&path) {
                        let _ = std::fs::remove_file(&path);
                    }
                    std::thread::sleep(Duration::from_millis(50));
                }
                Err(err) => return Err(err.to_string()),
            }
        }
    }
}

impl Drop for BuildLock {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

/// Whether a `create_new` failure means "another holder exists, retry".
///
/// Any other error (missing parent, path is not a directory, ...) is returned to
/// the caller at once instead of spinning until the deadline. Windows reports a
/// lock file that its previous holder is still deleting as access-denied, so that
/// code is retryable there.
fn lock_held(err: &std::io::Error) -> bool {
    let kind = err.kind();
    kind == ErrorKind::AlreadyExists || (cfg!(windows) && kind == ErrorKind::PermissionDenied)
}

/// Whether the lock file at *path* was left behind by a holder that died.
///
/// A missing or unreadable lock file is **not** stale: it was just released, and
/// removing "it" could delete a lock another process created in the meantime.
fn lock_stale(path: &Path) -> bool {
    let Ok(meta) = std::fs::metadata(path) else {
        return false;
    };
    let Ok(modified) = meta.modified() else {
        return false;
    };
    modified
        .elapsed()
        .is_ok_and(|elapsed| elapsed > Duration::from_secs(STALE_SECONDS))
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used)]

    use std::sync::Arc;
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::*;

    fn temp_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("cyt-lock-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn missing_lock_file_is_not_stale() {
        let dir = temp_dir("missing");
        assert!(!lock_stale(&dir.join(LOCK_NAME)));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn fresh_lock_file_is_not_stale_and_is_released_on_drop() {
        let dir = temp_dir("fresh");
        let lock = BuildLock::acquire(&dir).unwrap();
        assert!(!lock_stale(&dir.join(LOCK_NAME)));
        drop(lock);
        assert!(!dir.join(LOCK_NAME).exists());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn only_contention_errors_are_retried() {
        assert!(lock_held(&std::io::Error::from(ErrorKind::AlreadyExists)));
        assert!(!lock_held(&std::io::Error::from(ErrorKind::NotFound)));
        assert_eq!(
            lock_held(&std::io::Error::from(ErrorKind::PermissionDenied)),
            cfg!(windows)
        );
    }

    #[test]
    fn acquire_fails_fast_when_lock_dir_is_a_file() {
        let dir = temp_dir("unusable");
        let blocker = dir.join("not-a-dir");
        std::fs::write(&blocker, b"x").unwrap();
        let started = std::time::Instant::now();
        assert!(BuildLock::acquire(&blocker).is_err());
        assert!(started.elapsed() < Duration::from_secs(3));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn concurrent_acquire_never_overlaps() {
        let dir = temp_dir("overlap");
        let holders = Arc::new(AtomicUsize::new(0));
        let overlaps = Arc::new(AtomicUsize::new(0));
        let acquired = Arc::new(AtomicUsize::new(0));
        let threads: Vec<_> = (0..8)
            .map(|_| {
                let dir = dir.clone();
                let holders = Arc::clone(&holders);
                let overlaps = Arc::clone(&overlaps);
                let acquired = Arc::clone(&acquired);
                std::thread::spawn(move || {
                    for _ in 0..20 {
                        let Ok(lock) = BuildLock::acquire(&dir) else {
                            continue;
                        };
                        if holders.fetch_add(1, Ordering::SeqCst) != 0 {
                            overlaps.fetch_add(1, Ordering::SeqCst);
                        }
                        acquired.fetch_add(1, Ordering::SeqCst);
                        std::thread::yield_now();
                        holders.fetch_sub(1, Ordering::SeqCst);
                        drop(lock);
                    }
                })
            })
            .collect();
        for thread in threads {
            thread.join().unwrap();
        }
        assert_eq!(overlaps.load(Ordering::SeqCst), 0);
        assert!(acquired.load(Ordering::SeqCst) > 0);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
