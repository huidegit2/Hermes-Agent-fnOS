//! Static response source for the existing ASGI listener. Walk relative to a
//! directory fd so an update cannot redirect a checked path between stat/open.
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use std::ffi::CString;
use std::fs::File;
use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::MetadataExt;
use std::path::PathBuf;
use std::time::UNIX_EPOCH;

fn child(parent: &File, name: &str, flags: i32) -> io::Result<File> {
    if name.is_empty() || name == "." || name == ".." || name.contains(['/', '\\']) {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let name = CString::new(name)?;
    let flags = flags | libc::O_CLOEXEC | libc::O_NOFOLLOW | libc::O_NONBLOCK;
    // SAFETY: both arguments outlive openat. Take ownership only on success.
    let fd = unsafe { libc::openat(parent.as_raw_fd(), name.as_ptr(), flags) };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { File::from_raw_fd(fd) })
}

#[pyclass(frozen)]
pub struct Asset {
    file: File,
    #[pyo3(get)]
    size: u64,
    #[pyo3(get)]
    mtime_ns: u128,
    #[pyo3(get)]
    identity: (u64, u64, i64, i64),
}

impl Asset {
    fn open(root: PathBuf, relative: &str) -> io::Result<Option<Self>> {
        let mut dir = File::open(root)?;
        let mut parts = relative.split('/');
        let name = parts.next_back().unwrap_or_default();
        for part in parts {
            dir = child(&dir, part, libc::O_DIRECTORY)?;
        }
        let orig = child(&dir, name, libc::O_RDONLY)?.metadata()?;
        let file = child(&dir, &format!("{name}.gz"), libc::O_RDONLY)?;
        let gz = file.metadata()?;
        if !orig.is_file() || !gz.is_file() || gz.modified()? < orig.modified()? {
            return Ok(None);
        }
        let mtime_ns = gz
            .modified()?
            .duration_since(UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_nanos();
        Ok(Some(Self {
            file,
            size: gz.len(),
            mtime_ns,
            identity: (gz.dev(), gz.ino(), gz.ctime(), gz.ctime_nsec()),
        }))
    }
}

#[pymethods]
impl Asset {
    #[staticmethod]
    fn resolve(py: Python<'_>, root: PathBuf, relative: String) -> Option<Self> {
        py.detach(move || Self::open(root, &relative).ok().flatten())
    }

    fn read<'py>(&self, py: Python<'py>, count: usize) -> PyResult<Bound<'py, PyBytes>> {
        let bytes = py.detach(|| -> io::Result<_> {
            let mut buf = Vec::with_capacity(count);
            (&self.file).take(count as u64).read_to_end(&mut buf)?;
            Ok(buf)
        })?;
        Ok(PyBytes::new(py, &bytes))
    }
}
