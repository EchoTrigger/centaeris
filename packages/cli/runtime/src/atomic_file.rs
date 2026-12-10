use std::fs;
use std::io::Write;
use std::path::Path;
use tempfile::NamedTempFile;

#[cfg(windows)]
use std::os::windows::ffi::OsStrExt;
#[cfg(windows)]
use windows_sys::Win32::Storage::FileSystem::{
    MoveFileExW, SetFileAttributesW, FILE_ATTRIBUTE_NORMAL, MOVEFILE_REPLACE_EXISTING,
    MOVEFILE_WRITE_THROUGH,
};

/// Syncs complete content and atomically replaces the target. Failures clean only
/// owned temporary files; parent-directory durability is not guaranteed.
pub fn write_file_atomically(path: &Path, content: &[u8], label: &str) -> Result<(), String> {
    write_file_with_temporary(path, content, label, |parent| {
        let builder = tempfile::Builder::new();
        #[cfg(unix)]
        let builder = {
            use std::os::unix::fs::PermissionsExt;
            let mut builder = builder;
            // Match the previous OpenOptions creation mode, still subject to umask.
            builder.permissions(fs::Permissions::from_mode(0o666));
            builder
        };
        builder.tempfile_in(parent)
    })
}

/// Preserves the existing Session file's Unix access mode on replacement.
pub(crate) fn replace_session_file_atomically(
    path: &Path,
    content: &[u8],
    label: &str,
) -> Result<(), String> {
    #[cfg(unix)]
    let permissions = fs::symlink_metadata(path)
        .map_err(|error| format!("stat existing {label} failed: {error}"))?
        .permissions();
    write_file_with_temporary(path, content, label, |parent| {
        let temporary = NamedTempFile::new_in(parent)?;
        #[cfg(unix)]
        temporary.as_file().set_permissions(permissions)?;
        Ok(temporary)
    })
}

fn write_file_with_temporary(
    path: &Path,
    content: &[u8],
    label: &str,
    create_temporary: impl FnOnce(&Path) -> std::io::Result<NamedTempFile>,
) -> Result<(), String> {
    let parent = path
        .parent()
        .ok_or_else(|| format!("{label} path has no parent: {}", path.display()))?;
    fs::create_dir_all(parent)
        .map_err(|error| format!("create {label} parent dir failed: {error}"))?;
    path.file_name()
        .ok_or_else(|| format!("{label} path has no file name: {}", path.display()))?;
    let mut temporary = create_temporary(parent)
        .map_err(|error| format!("create temporary {label} failed: {error}"))?;
    temporary
        .write_all(content)
        .map_err(|error| format!("write temporary {label} failed: {error}"))?;
    temporary
        .as_file()
        .sync_all()
        .map_err(|error| format!("sync temporary {label} failed: {error}"))?;
    // Close the file handle before replacement, retaining owned-path cleanup on failure.
    // File content is synced; this does not add parent-directory durability guarantees.
    let mut temporary_path = temporary.into_temp_path();
    replace_file(&temporary_path, path)
        .map_err(|error| format!("replace {label} failed: {error}"))?;
    temporary_path.disable_cleanup(true);
    Ok(())
}

/// Publishes a synced temporary file and returns its still-open writer.
pub(crate) fn publish_open_temporary(
    temporary: NamedTempFile,
    target: &Path,
    mode: OpenFilePublication,
) -> std::io::Result<fs::File> {
    #[cfg(not(windows))]
    {
        match mode {
            OpenFilePublication::Create => temporary.persist_noclobber(target),
            OpenFilePublication::Replace => temporary.persist(target),
        }
        .map_err(|error| error.error)
    }
    #[cfg(windows)]
    {
        rename_open_file(temporary.as_file(), target, mode)?;
        let (file, mut path) = temporary.into_parts();
        path.disable_cleanup(true);
        Ok(file)
    }
}

pub(crate) enum OpenFilePublication {
    Create,
    Replace,
}

#[cfg(windows)]
fn rename_open_file(
    file: &fs::File,
    target: &Path,
    mode: OpenFilePublication,
) -> std::io::Result<()> {
    use std::io;
    use std::mem::{offset_of, size_of};
    use std::os::windows::io::{AsRawHandle, FromRawHandle};
    use windows_sys::Win32::Foundation::INVALID_HANDLE_VALUE;
    use windows_sys::Win32::Storage::FileSystem::{
        FileRenameInfo, FileRenameInfoEx, ReOpenFile, SetFileInformationByHandle, DELETE,
        FILE_RENAME_INFO, FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
    };

    // Limit DELETE access to this operation so the returned writer keeps its original sharing.
    // SAFETY: The writer owns a valid handle opened for all three sharing modes.
    let rename_handle = unsafe {
        ReOpenFile(
            file.as_raw_handle(),
            DELETE,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            0,
        )
    };
    if rename_handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: ReOpenFile returned a new owned handle to the same file.
    let rename_file = unsafe { fs::File::from_raw_handle(rename_handle) };

    // POSIX replacement allows existing readers to finish against the previous file.
    const FILE_RENAME_REPLACE_IF_EXISTS: u32 = 1;
    const FILE_RENAME_POSIX_SEMANTICS: u32 = 2;
    let (class, flags) = match mode {
        OpenFilePublication::Create => (FileRenameInfo, 0),
        OpenFilePublication::Replace => (
            FileRenameInfoEx,
            FILE_RENAME_REPLACE_IF_EXISTS | FILE_RENAME_POSIX_SEMANTICS,
        ),
    };
    let name = windows_file_path(target)?
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect::<Vec<_>>();
    let name_offset = offset_of!(FILE_RENAME_INFO, FileName);
    let buffer_size =
        (name_offset + size_of::<u16>() * name.len()).max(size_of::<FILE_RENAME_INFO>());
    let mut buffer = vec![0usize; buffer_size.div_ceil(size_of::<usize>())];
    let buffer_size = u32::try_from(buffer_size).map_err(|_| {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "rename target path is too long",
        )
    })?;
    let name_length = (name.len() - 1) * size_of::<u16>();
    // SAFETY: The zeroed word buffer aligns FILE_RENAME_INFO and fits its header
    // and the full UTF-16 path, including the NUL required by the Win32 wrapper.
    let result = unsafe {
        let header = buffer.as_mut_ptr().cast::<FILE_RENAME_INFO>();
        (*header).Anonymous.Flags = flags;
        (*header).FileNameLength = name_length as u32;
        std::ptr::copy_nonoverlapping(
            name.as_ptr(),
            buffer
                .as_mut_ptr()
                .cast::<u8>()
                .add(name_offset)
                .cast::<u16>(),
            name.len(),
        );
        SetFileInformationByHandle(
            rename_file.as_raw_handle(),
            class,
            buffer.as_ptr().cast(),
            buffer_size,
        )
    };
    if result == 0 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

#[cfg(not(windows))]
fn replace_file(source: &Path, target: &Path) -> std::io::Result<()> {
    fs::rename(source, target)
}

// Win32 APIs do not apply Rust's automatic extended-length path conversion.
#[cfg(windows)]
pub(crate) fn windows_file_path(path: &Path) -> std::io::Result<std::path::PathBuf> {
    let parent = path.parent().ok_or_else(|| {
        std::io::Error::new(std::io::ErrorKind::InvalidInput, "file parent is missing")
    })?;
    let parent = if parent.as_os_str().is_empty() {
        Path::new(".")
    } else {
        parent
    };
    let parent = fs::canonicalize(parent)?;
    let name = path.file_name().ok_or_else(|| {
        std::io::Error::new(std::io::ErrorKind::InvalidInput, "filename is missing")
    })?;
    Ok(parent.join(name))
}

#[cfg(windows)]
fn replace_file(source: &Path, target: &Path) -> std::io::Result<()> {
    move_windows_file(source, target, MOVEFILE_REPLACE_EXISTING)
}

#[cfg(windows)]
pub(crate) fn move_new_file_write_through(source: &Path, target: &Path) -> std::io::Result<()> {
    move_windows_file(source, target, 0)
}

#[cfg(windows)]
fn move_windows_file(source: &Path, target: &Path, flags: u32) -> std::io::Result<()> {
    let source_path = windows_file_path(source)?;
    let target_path = windows_file_path(target)?;
    let source = source_path
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect::<Vec<_>>();
    let target = target_path
        .as_os_str()
        .encode_wide()
        .chain(std::iter::once(0))
        .collect::<Vec<_>>();
    // NamedTempFile marks Windows files temporary; publication must clear that hint.
    if unsafe { SetFileAttributesW(source.as_ptr(), FILE_ATTRIBUTE_NORMAL) } == 0 {
        return Err(std::io::Error::last_os_error());
    }
    let result = unsafe {
        MoveFileExW(
            source.as_ptr(),
            target.as_ptr(),
            flags | MOVEFILE_WRITE_THROUGH,
        )
    };
    if result == 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

pub(crate) fn sync_parent_directory(path: &Path, label: &str) -> Result<(), String> {
    let parent = path.parent().ok_or_else(|| format!("{label} is missing"))?;
    sync_directory(parent, label)
}

#[cfg(windows)]
fn sync_directory(path: &Path, label: &str) -> Result<(), String> {
    use std::os::windows::fs::OpenOptionsExt;
    use windows_sys::Win32::Storage::FileSystem::FILE_FLAG_BACKUP_SEMANTICS;

    let directory = fs::OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)
        .map_err(|error| format!("open {label} failed for {}: {error}", path.display()))?;
    match directory.sync_all() {
        Ok(()) => Ok(()),
        // Windows replacement already uses a write-through rename.
        Err(error) if error.raw_os_error() == Some(5) => Ok(()),
        Err(error) => Err(format!(
            "sync {label} failed for {}: {error}",
            path.display()
        )),
    }
}

#[cfg(not(windows))]
fn sync_directory(path: &Path, label: &str) -> Result<(), String> {
    fs::File::open(path)
        .and_then(|directory| directory.sync_all())
        .map_err(|error| format!("sync {label} failed for {}: {error}", path.display()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn assert_only_target(root: &Path, target: &Path) {
        let entries: Vec<_> = fs::read_dir(root)
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .collect();
        assert_eq!(entries, vec![target.to_path_buf()]);
    }

    #[test]
    fn failed_exclusive_creation_preserves_other_writers_temporary_file() {
        let root = tempfile::tempdir().unwrap();
        let target = root.path().join("target");
        let other_temporary = root.path().join("other-writer.tmp");
        fs::write(&target, b"old").unwrap();
        fs::write(&other_temporary, b"other writer").unwrap();
        let result = write_file_with_temporary(&target, b"new", "test", |parent| {
            tempfile::Builder::new()
                .prefix("other-writer.tmp")
                .rand_bytes(0)
                .tempfile_in(parent)
        });
        assert!(result
            .unwrap_err()
            .starts_with("create temporary test failed:"));
        assert_eq!(fs::read(&target).unwrap(), b"old");
        assert_eq!(fs::read(&other_temporary).unwrap(), b"other writer");
        assert_eq!(fs::read_dir(root.path()).unwrap().count(), 2);
    }

    #[test]
    fn failed_write_preserves_target_and_cleans_owned_temporary() {
        let root = tempfile::tempdir().unwrap();
        let target = root.path().join("target");
        fs::write(&target, b"old").unwrap();
        let result = write_file_with_temporary(&target, b"new", "test", |parent| {
            let temporary = NamedTempFile::new_in(parent)?.into_temp_path();
            let read_only = fs::File::open(&temporary)?;
            Ok(NamedTempFile::from_parts(read_only, temporary))
        });
        assert!(result
            .unwrap_err()
            .starts_with("write temporary test failed:"));
        assert_eq!(fs::read(&target).unwrap(), b"old");
        assert_only_target(root.path(), &target);
    }

    #[test]
    fn failed_replacement_preserves_target_directory_and_cleans_temporary() {
        let root = tempfile::tempdir().unwrap();
        let target = root.path().join("target");
        fs::create_dir(&target).unwrap();
        fs::write(target.join("old"), b"old").unwrap();
        let error = write_file_atomically(&target, b"new", "test").unwrap_err();
        assert!(error.starts_with("replace test failed:"));
        assert_eq!(fs::read(target.join("old")).unwrap(), b"old");
        assert_only_target(root.path(), &target);
    }

    #[test]
    fn concurrent_writes_publish_a_complete_payload_without_temporary_leftovers() {
        let root = tempfile::tempdir().unwrap();
        let target = root.path().join("target");
        fs::write(&target, b"old").unwrap();
        let payloads: Vec<_> = (0..16).map(|writer| vec![writer; 32 * 1024]).collect();
        let barrier = std::sync::Barrier::new(payloads.len());
        let results = std::thread::scope(|scope| {
            let writers: Vec<_> = payloads
                .iter()
                .map(|payload| {
                    let target = &target;
                    let barrier = &barrier;
                    scope.spawn(move || {
                        barrier.wait();
                        write_file_atomically(target, payload, "test")
                    })
                })
                .collect();
            writers
                .into_iter()
                .map(|writer| writer.join().unwrap())
                .collect::<Vec<_>>()
        });
        assert!(results.iter().any(Result::is_ok));
        for result in results {
            // Windows may reject simultaneous target replacements. Ownership cleanup
            // must remain correct whether publication succeeds or fails.
            if cfg!(windows) {
                if let Err(error) = result {
                    assert!(error.starts_with("replace test failed:"));
                }
            } else {
                result.unwrap();
            }
        }
        let actual = fs::read(&target).unwrap();
        assert!(payloads.contains(&actual));
        assert_only_target(root.path(), &target);
    }

    #[test]
    fn successful_write_creates_parents_and_replaces_existing_target() {
        let root = tempfile::tempdir().unwrap();
        let target = root.path().join("nested/target");
        write_file_atomically(&target, b"old", "test").unwrap();
        write_file_atomically(&target, b"new", "test").unwrap();
        assert_eq!(fs::read(&target).unwrap(), b"new");
        #[cfg(windows)]
        {
            use windows_sys::Win32::Storage::FileSystem::{
                GetFileAttributesW, FILE_ATTRIBUTE_TEMPORARY, INVALID_FILE_ATTRIBUTES,
            };
            let path: Vec<_> = target
                .as_os_str()
                .encode_wide()
                .chain(std::iter::once(0))
                .collect();
            let attributes = unsafe { GetFileAttributesW(path.as_ptr()) };
            assert_ne!(attributes, INVALID_FILE_ATTRIBUTES);
            assert_eq!(attributes & FILE_ATTRIBUTE_TEMPORARY, 0);
        }
        assert_only_target(target.parent().unwrap(), &target);
    }

    #[cfg(unix)]
    #[test]
    fn published_mode_matches_regular_file_creation_under_current_umask() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempfile::tempdir().unwrap();
        let control = root.path().join("control");
        let target = root.path().join("target");
        fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&control)
            .unwrap();
        write_file_atomically(&target, b"new", "test").unwrap();
        let mode = |path: &Path| fs::metadata(path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&target), mode(&control));
    }

    #[cfg(windows)]
    #[test]
    fn target_without_delete_sharing_preserves_old_content_on_replacement_failure() {
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::{FILE_SHARE_READ, FILE_SHARE_WRITE};
        let root = tempfile::tempdir().unwrap();
        let target = root.path().join("target");
        fs::write(&target, b"old").unwrap();
        let held = fs::OpenOptions::new()
            .read(true)
            .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
            .open(&target)
            .unwrap();
        let error = write_file_atomically(&target, b"new", "test").unwrap_err();
        assert!(error.starts_with("replace test failed:"));
        assert_eq!(fs::read(&target).unwrap(), b"old");
        assert_only_target(root.path(), &target);
        drop(held);
    }
}

#[cfg(all(test, windows))]
#[test]
fn atomic_replace_supports_long_dedicated_profile_paths() {
    let root = tempfile::tempdir().unwrap();
    let mut directory = root.path().to_path_buf();
    while directory.as_os_str().len() < 280 {
        directory.push("dedicated-profile-operation-receipts");
    }
    fs::create_dir_all(&directory).unwrap();
    let target = directory.join("receipt.json");
    write_file_atomically(&target, b"first", "long receipt").unwrap();
    write_file_atomically(&target, b"replacement", "long receipt").unwrap();
    assert_eq!(fs::read(&target).unwrap(), b"replacement");
    assert_eq!(fs::read_dir(&directory).unwrap().count(), 1);
}
