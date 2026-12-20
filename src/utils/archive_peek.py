"""
Zero-VM selective archive inspection helper for Phase 0–2 metadata planning.

Strictly self-contained inside `src/utils/` (never imports `vm_daemon/`) so the
Cloud Run control-plane container can safely peek `.zip`, `.tar.gz`, and `.tgz`
archives without extracting the full archive or waking the sandbox VM.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import shutil
import stat
import tarfile
import tempfile
import zipfile
from typing import Any

logger = logging.getLogger("eeg_agent.archive_peek")

ARCHIVE_EXTENSIONS = (".tar.gz", ".tgz", ".zip")
EEG_FILE_EXTENSIONS = (".fif", ".set", ".edf", ".bdf", ".vhdr", ".cnt", ".cdt", ".xdf")
MAX_ARCHIVE_MEMBERS = 5000
MAX_SINGLE_PEEK_FILE_BYTES = 100 * 1024 * 1024  # 100 MiB
MAX_TOTAL_PEEK_BYTES = 250 * 1024 * 1024        # 250 MiB
MAX_DESCRIPTOR_BYTES = 2 * 1024 * 1024          # 2 MiB per README/JSON/TSV

_SIDECAR_EXTS: dict[str, tuple[str, ...]] = {
    ".vhdr": (".vmrk", ".eeg"),
    ".set": (".fdt",),
    ".cdt": (".cdt.dpa", ".cdt.cef", ".cdt.ceo", ".dpa", ".cef", ".ceo"),
}


def is_archive_path(path: str) -> bool:
    """Return True if `path` ends with a supported archive suffix."""
    lower = (path or "").lower()
    return lower.endswith(ARCHIVE_EXTENSIONS)


def archive_extract_stem(path: str) -> str:
    """Mirror `vm_daemon.archive_guard.archive_stem`: strip `.tar.gz`, `.tgz`, `.zip`."""
    base = posixpath.basename((path or "").replace("\\", "/"))
    lower = base.lower()
    for ext in (".tar.gz", ".tgz", ".zip"):
        if lower.endswith(ext):
            return base[: -len(ext)] or "dataset"
    return posixpath.splitext(base)[0] or "dataset"


def _validate_member_rel_path(raw_name: str) -> str:
    """Validate an archive member path, blocking traversal and absolute paths."""
    if not isinstance(raw_name, str) or "\x00" in raw_name:
        raise ValueError(f"Unsafe archive member name: {raw_name!r}")
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise ValueError(f"Absolute path in archive is forbidden: {raw_name!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal in archive is forbidden: {raw_name!r}")
    return "/".join(parts)


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def _is_small_descriptor(rel_path: str) -> bool:
    name = posixpath.basename(rel_path).lower()
    if name in {"dataset_description.json", "participants.tsv", "participants.json"}:
        return True
    if name.startswith("readme"):
        return True
    if name.endswith(("_events.tsv", "_channels.tsv", "_eeg.json", "_events.json", "_channels.json")):
        return True
    return False


def _is_eeg_entry(rel_path: str) -> bool:
    lower = rel_path.lower()
    parts = set(lower.split("/"))
    if "derivatives" in parts or "tmp" in parts:
        return False
    return lower.endswith(EEG_FILE_EXTENSIONS) or ".mff/" in lower


def _detect_single_wrapper_dir(member_paths: list[str]) -> str:
    """Return single top-level directory name if all members live inside one folder."""
    top_levels = {p.split("/", 1)[0] for p in member_paths if "/" in p}
    root_files = [p for p in member_paths if "/" not in p]
    if len(top_levels) == 1 and not root_files:
        return next(iter(top_levels))
    return ""


def _safe_extract_zip_members(
    zf: zipfile.ZipFile,
    selected: list[zipfile.ZipInfo],
    dest_root: str,
) -> list[str]:
    extracted: list[str] = []
    total_bytes = 0
    real_dest = os.path.realpath(dest_root)
    for info in selected:
        if _is_zip_symlink(info):
            raise ValueError(f"Symlink in archive is forbidden: {info.filename!r}")
        if info.is_dir():
            continue
        rel = _validate_member_rel_path(info.filename)
        if not rel:
            continue
        if info.file_size > MAX_SINGLE_PEEK_FILE_BYTES:
            continue
        total_bytes += info.file_size
        if total_bytes > MAX_TOTAL_PEEK_BYTES:
            break
        target = os.path.realpath(os.path.join(real_dest, *rel.split("/")))
        if os.path.commonpath([real_dest, target]) != real_dest:
            raise ValueError(f"Archive member escapes temp directory: {info.filename!r}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            written = 0
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_SINGLE_PEEK_FILE_BYTES:
                    raise ValueError(f"Archive member exceeded size limit: {info.filename!r}")
                dst.write(chunk)
        extracted.append(rel)
    return extracted


def _safe_extract_tar_members(
    tf: tarfile.TarFile,
    selected: list[tarfile.TarInfo],
    dest_root: str,
) -> list[str]:
    extracted: list[str] = []
    total_bytes = 0
    real_dest = os.path.realpath(dest_root)
    for info in selected:
        if info.issym() or info.islnk() or info.ischr() or info.isblk() or info.isfifo():
            raise ValueError(f"Special/link entry in archive is forbidden: {info.name!r}")
        if not info.isfile():
            continue
        rel = _validate_member_rel_path(info.name)
        if not rel:
            continue
        if info.size > MAX_SINGLE_PEEK_FILE_BYTES:
            continue
        total_bytes += info.size
        if total_bytes > MAX_TOTAL_PEEK_BYTES:
            break
        target = os.path.realpath(os.path.join(real_dest, *rel.split("/")))
        if os.path.commonpath([real_dest, target]) != real_dest:
            raise ValueError(f"Archive member escapes temp directory: {info.name!r}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        src = tf.extractfile(info)
        if src is None:
            continue
        with src, open(target, "wb") as dst:
            written = 0
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_SINGLE_PEEK_FILE_BYTES:
                    raise ValueError(f"Archive member exceeded size limit: {info.name!r}")
                dst.write(chunk)
        extracted.append(rel)
    return extracted


def _select_peek_paths(member_paths: list[str], sizes: dict[str, int]) -> tuple[list[str], list[str], str | None]:
    """Choose descriptor files + 1 representative EEG recording (+ sidecars) to extract."""
    eeg_candidates = sorted(p for p in member_paths if p.lower().endswith(EEG_FILE_EXTENSIONS))
    mff_dirs = sorted(
        {
            p.split(".mff/", 1)[0] + ".mff"
            for p in member_paths
            if ".mff/" in p.lower()
            and "derivatives" not in set(p.lower().split("/"))
            and "tmp" not in set(p.lower().split("/"))
        }
    )

    selected: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        if p not in seen:
            seen.add(p)
            selected.append(p)

    # Descriptors (cap sidecar count to 1 events, 1 channels, 1 eeg.json)
    picked_events = picked_channels = picked_eeg_json = False
    for p in sorted(member_paths):
        lower = p.lower()
        name = posixpath.basename(lower)
        if sizes.get(p, 0) > MAX_DESCRIPTOR_BYTES:
            continue
        if name in {"dataset_description.json", "participants.tsv", "participants.json"} or name.startswith("readme"):
            _add(p)
        elif name.endswith("_events.tsv") and not picked_events:
            _add(p)
            picked_events = True
        elif name.endswith("_channels.tsv") and not picked_channels:
            _add(p)
            picked_channels = True
        elif name.endswith("_eeg.json") and not picked_eeg_json:
            _add(p)
            picked_eeg_json = True

    rep_target: str | None = None
    lower_lookup = {p.lower(): p for p in member_paths}

    if eeg_candidates:
        rep_target = eeg_candidates[0]
        _add(rep_target)
        stem, ext = posixpath.splitext(rep_target)
        for s_ext in _SIDECAR_EXTS.get(ext.lower(), ()):
            for cand_key in (f"{stem}{s_ext}".lower(), f"{rep_target}{s_ext}".lower()):
                if cand_key in lower_lookup:
                    _add(lower_lookup[cand_key])
    elif mff_dirs:
        rep_target = mff_dirs[0]
        prefix = rep_target + "/"
        for p in sorted(member_paths):
            if p.startswith(prefix):
                _add(p)

    return selected, eeg_candidates + mff_dirs, rep_target


def peek_archive_dataset(archive_path: str, archive_rel_path: str) -> dict[str, Any]:
    """
    Safely inspect a `.zip`, `.tar.gz`, or `.tgz` EEG archive without extracting
    the entire dataset or waking the sandbox VM.

    Returns dict with keys:
      - `metadata_json`: JSON string describing dataset & representative header
      - `is_bids`: bool
      - `container_data_path`: `/mnt/data/<stem>[/<wrapper_dir>]`
      - `privacy_notice`: str (non-empty when PHI fields were redacted)
    """
    stem = archive_extract_stem(archive_rel_path)
    tmp_dir = tempfile.mkdtemp(prefix="eeg_archive_peek_")
    old_data_dir = os.environ.get("EEG_DATA_DIR")
    try:
        lower = archive_path.lower()
        member_paths: list[str] = []
        sizes: dict[str, int] = {}
        is_zip = lower.endswith(".zip")

        if is_zip:
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ARCHIVE_MEMBERS:
                    raise ValueError(
                        f"Archive contains {len(infos)} members (exceeds peek cap {MAX_ARCHIVE_MEMBERS})."
                    )
                by_rel: dict[str, zipfile.ZipInfo] = {}
                for info in infos:
                    if _is_zip_symlink(info):
                        raise ValueError(f"Symlink in archive is forbidden: {info.filename!r}")
                    rel = _validate_member_rel_path(info.filename)
                    if info.is_dir() or not rel:
                        continue
                    member_paths.append(rel)
                    sizes[rel] = info.file_size
                    by_rel[rel] = info
                selected_rels, all_eeg, rep_rel = _select_peek_paths(member_paths, sizes)
                _safe_extract_zip_members(zf, [by_rel[r] for r in selected_rels if r in by_rel], tmp_dir)
        else:
            with tarfile.open(archive_path, "r:*") as tf:
                members = tf.getmembers()
                if len(members) > MAX_ARCHIVE_MEMBERS:
                    raise ValueError(
                        f"Archive contains {len(members)} members (exceeds peek cap {MAX_ARCHIVE_MEMBERS})."
                    )
                by_rel_tar: dict[str, tarfile.TarInfo] = {}
                for info in members:
                    if info.issym() or info.islnk() or info.ischr() or info.isblk() or info.isfifo():
                        raise ValueError(f"Special/link entry in archive is forbidden: {info.name!r}")
                    rel = _validate_member_rel_path(info.name)
                    if not info.isfile() or not rel:
                        continue
                    member_paths.append(rel)
                    sizes[rel] = info.size
                    by_rel_tar[rel] = info
                selected_rels, all_eeg, rep_rel = _select_peek_paths(member_paths, sizes)
                _safe_extract_tar_members(tf, [by_rel_tar[r] for r in selected_rels if r in by_rel_tar], tmp_dir)

        wrapper_dir = _detect_single_wrapper_dir(member_paths)
        dataset_root = os.path.join(tmp_dir, wrapper_dir) if wrapper_dir else tmp_dir
        container_data_path = (
            f"/mnt/data/{stem}/{wrapper_dir}" if wrapper_dir else f"/mnt/data/{stem}"
        )
        is_bids = os.path.isfile(os.path.join(dataset_root, "dataset_description.json"))

        # Temporarily point EEG_DATA_DIR at tmp_dir so confined tools inspect the peeked files
        os.environ["EEG_DATA_DIR"] = tmp_dir
        privacy_notice = ""
        if is_bids:
            from src.tools.bids_inspector import bids_inspector

            raw_json = bids_inspector.invoke(wrapper_dir or ".")
            parsed = json.loads(raw_json) if isinstance(raw_json, str) else {}
            parsed["bids_root"] = container_data_path
            parsed["archive_source"] = archive_rel_path
            parsed["archive_total_files"] = len(member_paths)
            parsed["archive_total_eeg_files"] = len(all_eeg)
            privacy_notice = str(parsed.get("privacy_notice") or "")
            metadata_json = json.dumps(parsed, indent=2)
        else:
            rep_meta: dict[str, Any] = {}
            if rep_rel:
                full_rep = os.path.join(tmp_dir, *rep_rel.split("/"))
                if os.path.exists(full_rep):
                    from src.tools.metadata_extractor import metadata_extractor

                    rep_json = metadata_extractor.invoke(rep_rel)
                    rep_meta = json.loads(rep_json) if isinstance(rep_json, str) else {}
                    privacy_notice = str(rep_meta.get("privacy_notice") or "")
                    rep_meta["file_path"] = f"/mnt/data/{stem}/{rep_rel}"
            metadata_json = json.dumps(
                {
                    "archive_source": archive_rel_path,
                    "container_data_path": container_data_path,
                    "is_bids": False,
                    "archive_total_files": len(member_paths),
                    "archive_total_eeg_files": len(all_eeg),
                    "sample_eeg_files": all_eeg[:30],
                    "representative_metadata": rep_meta,
                    **({"privacy_notice": privacy_notice} if privacy_notice else {}),
                },
                indent=2,
            )

        return {
            "metadata_json": metadata_json,
            "is_bids": is_bids,
            "container_data_path": container_data_path,
            "privacy_notice": privacy_notice,
        }
    finally:
        if old_data_dir is None:
            os.environ.pop("EEG_DATA_DIR", None)
        else:
            os.environ["EEG_DATA_DIR"] = old_data_dir
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception as exc:
            logger.debug("Failed to clean archive peek temp dir %s: %s", tmp_dir, exc)
