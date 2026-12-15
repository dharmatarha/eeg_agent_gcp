"""Hardened archive extraction blocking Zip-Slip, Tar-Slip, symlinks, and zip bombs."""

import os
import posixpath
import shutil
import stat
import tarfile
import zipfile

_CHUNK_BYTES = 64 * 1024


class ArchiveSecurityError(ValueError):
    """Raised when an archive violates path, file-type, count, or byte-cap guards."""


def is_supported_archive(filename: str) -> bool:
    """Return True if `filename` has a supported EEG dataset archive suffix."""
    lower = (filename or "").strip().lower()
    return lower.endswith(".zip") or lower.endswith(".tar.gz") or lower.endswith(".tgz")


def archive_stem(filename: str) -> str:
    """Return archive basename stripped of `.zip`, `.tar.gz`, or `.tgz`."""
    base = posixpath.basename(filename.strip().rstrip("/"))
    lower = base.lower()
    if lower.endswith(".tar.gz"):
        return base[:-7] or "dataset"
    if lower.endswith(".tgz"):
        return base[:-4] or "dataset"
    if lower.endswith(".zip"):
        return base[:-4] or "dataset"
    return posixpath.splitext(base)[0] or "dataset"


def _validate_member_rel_path(member_name: str) -> str:
    """Validate an archive member path, blocking traversal, drives, and control chars."""
    if not isinstance(member_name, str):
        raise ArchiveSecurityError("Archive member path must be a string.")
    if "\x00" in member_name or "\\" in member_name or member_name.startswith("/"):
        raise ArchiveSecurityError(f"Disallowed archive member path: {member_name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in member_name):
        raise ArchiveSecurityError(f"Disallowed control character in archive path: {member_name!r}")

    clean = member_name.rstrip("/")
    if not clean:
        raise ArchiveSecurityError(f"Disallowed empty archive member path: {member_name!r}")

    parts = clean.split("/")
    if len(parts[0]) >= 2 and parts[0][1] == ":" and parts[0][0].isalpha():
        raise ArchiveSecurityError(f"Disallowed drive-prefixed archive path: {member_name!r}")

    for part in parts:
        if part in {"", ".", ".."}:
            raise ArchiveSecurityError(f"Disallowed path component in archive member: {member_name!r}")

    normalized = posixpath.normpath(clean)
    if normalized in {"", ".", ".."} or normalized.startswith("../") or normalized.startswith("/"):
        raise ArchiveSecurityError(f"Disallowed normalized archive path: {member_name!r}")
    return normalized


def _ensure_no_symlink_components(dest_root: str, target_path: str) -> None:
    """Ensure `target_path` stays strictly confined under `dest_root` with no symlinks."""
    real_root = os.path.realpath(os.path.abspath(dest_root))
    abs_target = os.path.abspath(target_path)
    real_target = os.path.realpath(abs_target)
    try:
        contained = os.path.commonpath([real_root, real_target]) == real_root
    except ValueError:
        contained = False
    if not contained or real_target == real_root:
        raise ArchiveSecurityError(f"Archive member escapes destination root: {target_path!r}")

    rel = os.path.relpath(abs_target, real_root)
    cur = real_root
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            raise ArchiveSecurityError(f"Encountered disallowed symlink in extraction path: {cur!r}")


def _cleanup_partial_dir(dest_dir: str, existed_before: bool) -> None:
    if existed_before:
        if os.path.isdir(dest_dir):
            for entry in os.listdir(dest_dir):
                full = os.path.join(dest_dir, entry)
                if os.path.isdir(full) and not os.path.islink(full):
                    shutil.rmtree(full, ignore_errors=True)
                else:
                    try:
                        os.unlink(full)
                    except OSError:
                        pass
    else:
        shutil.rmtree(dest_dir, ignore_errors=True)


def safe_extract_zip(
    archive_path: str,
    dest_dir: str,
    max_total_bytes: int = 20 * 1024 * 1024 * 1024,
    max_files: int = 50000,
) -> tuple[list[str], int]:
    """Safely extract a `.zip` file into `dest_dir`, returning `(rel_files, total_bytes)`."""
    existed_before = os.path.exists(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)
    real_root = os.path.realpath(os.path.abspath(dest_dir))

    extracted_files: list[str] = []
    total_bytes = 0

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                raw_mode = info.external_attr >> 16
                if raw_mode:
                    if stat.S_ISLNK(raw_mode):
                        raise ArchiveSecurityError(
                            f"Disallowed symlink entry in zip archive: {info.filename!r}"
                        )
                    fmt = stat.S_IFMT(raw_mode)
                    if fmt and fmt not in {stat.S_IFREG, stat.S_IFDIR}:
                        raise ArchiveSecurityError(
                            f"Disallowed special file type (mode={oct(raw_mode)}) for {info.filename!r}"
                        )

                rel = _validate_member_rel_path(info.filename)
                target = os.path.join(real_root, *rel.split("/"))
                _ensure_no_symlink_components(real_root, target)

                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue

                if len(extracted_files) + 1 > max_files:
                    raise ArchiveSecurityError(
                        f"Archive exceeds maximum allowed file count ({max_files})."
                    )

                os.makedirs(os.path.dirname(target), exist_ok=True)
                _ensure_no_symlink_components(real_root, target)

                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_total_bytes:
                            raise ArchiveSecurityError(
                                f"Archive exceeds uncompressed size limit ({max_total_bytes} bytes)."
                            )
                        dst.write(chunk)

                extracted_files.append(rel)
    except Exception:
        _cleanup_partial_dir(dest_dir, existed_before)
        raise

    return sorted(extracted_files), total_bytes


def safe_extract_tar(
    archive_path: str,
    dest_dir: str,
    max_total_bytes: int = 20 * 1024 * 1024 * 1024,
    max_files: int = 50000,
) -> tuple[list[str], int]:
    """Safely extract a `.tar.gz`/`.tgz`/`.tar` archive into `dest_dir`."""
    existed_before = os.path.exists(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)
    real_root = os.path.realpath(os.path.abspath(dest_dir))

    extracted_files: list[str] = []
    total_bytes = 0

    try:
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf:
                if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                    raise ArchiveSecurityError(
                        f"Disallowed non-regular/link entry in tar archive: {member.name!r}"
                    )

                rel = _validate_member_rel_path(member.name)
                target = os.path.join(real_root, *rel.split("/"))
                _ensure_no_symlink_components(real_root, target)

                if member.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue

                if len(extracted_files) + 1 > max_files:
                    raise ArchiveSecurityError(
                        f"Archive exceeds maximum allowed file count ({max_files})."
                    )

                src = tf.extractfile(member)
                if src is None:
                    raise ArchiveSecurityError(f"Unreadable file entry in tar archive: {member.name!r}")

                os.makedirs(os.path.dirname(target), exist_ok=True)
                _ensure_no_symlink_components(real_root, target)

                with src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_total_bytes:
                            raise ArchiveSecurityError(
                                f"Archive exceeds uncompressed size limit ({max_total_bytes} bytes)."
                            )
                        dst.write(chunk)

                extracted_files.append(rel)
    except Exception:
        _cleanup_partial_dir(dest_dir, existed_before)
        raise

    return sorted(extracted_files), total_bytes


def safe_extract_archive(
    archive_path: str,
    dest_dir: str,
    max_total_bytes: int = 20 * 1024 * 1024 * 1024,
    max_files: int = 50000,
) -> tuple[list[str], int]:
    """Dispatch safe extraction based on supported archive extension."""
    lower = archive_path.lower()
    if lower.endswith(".zip"):
        return safe_extract_zip(
            archive_path,
            dest_dir,
            max_total_bytes=max_total_bytes,
            max_files=max_files,
        )
    if lower.endswith(".tar.gz") or lower.endswith(".tgz") or lower.endswith(".tar"):
        return safe_extract_tar(
            archive_path,
            dest_dir,
            max_total_bytes=max_total_bytes,
            max_files=max_files,
        )
    raise ArchiveSecurityError(f"Unsupported archive format: {archive_path!r}")
