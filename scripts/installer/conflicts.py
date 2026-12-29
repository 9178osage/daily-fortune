"""Preserved source records and concurrent-edit conflict notice delivery."""
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Optional
import uuid

from . import config as _cfg
from . import fs_ops as _fs
from . import payloads as _pld
from . import unlink_safe as _ulk


def _parse_preserved_source_payload(
    prefix: Path,
    data: object,
) -> Optional[tuple[Path, str, str, Path]]:
    if not isinstance(data, dict) or set(data.keys()) != {"schema", "archive", "expected_hash", "slot"}:
        return None
    if type(data.get("schema")) is not int or data.get("schema") != 1:
        return None
    slot = data.get("slot")
    expected_hash = data.get("expected_hash")
    archive_str = data.get("archive")
    if slot != _cfg.LAUNCHER.as_posix():
        return None
    if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        return None
    if not isinstance(archive_str, str) or not archive_str:
        return None
    archive_path = Path(archive_str)
    if not archive_path.is_absolute() or ".." in archive_path.parts:
        return None
    launcher_parts = _cfg.LAUNCHER.parts
    try:
        resolved_prefix = prefix.resolve()
    except OSError:
        return None
    for root_cand in _ulk._preserved_source_allowed_roots(prefix):
        try:
            rel = archive_path.relative_to(root_cand)
        except ValueError:
            continue
        if (
            len(rel.parts) == 1 + len(launcher_parts)
            and _cfg.PRESERVED_UUID_NAME.fullmatch(rel.parts[0]) is not None
            and Path(*rel.parts[1:]) == _cfg.LAUNCHER
        ):
            try:
                resolved_archive = archive_path.resolve(strict=False)
                resolved_root = root_cand.resolve()
                _cfg.safe_parent_chain(prefix, archive_path.parent)
            except (OSError, RuntimeError, _cfg.InstallError):
                return None
            if (
                not resolved_archive.is_relative_to(resolved_prefix)
                or not resolved_archive.is_relative_to(resolved_root)
            ):
                return None
            return archive_path, expected_hash, slot, root_cand
    return None


def _parse_preserved_source_record(prefix: Path, path: Path) -> Optional[tuple[Path, str, str, Path]]:
    if path.name != _cfg.PRESERVED_SOURCE_RECORD or not _cfg.regular(path):
        return None
    try:
        data = _cfg.read_json(path, "跨卷恢复归档记录")
    except (OSError, _cfg.InstallError, UnicodeError):
        return None
    return _parse_preserved_source_payload(prefix, data)


def _recover_preserved_source_record_temp(
    prefix: Path,
    pending: Path,
    source: Path,
    expected_hash: str,
) -> None:
    record = pending / _cfg.PRESERVED_SOURCE_RECORD
    temp = pending / _cfg.PRESERVED_SOURCE_TEMP_RECORD
    if not _cfg.exists(temp):
        return
    _cfg.safe_parent_chain(prefix, pending)
    if not _cfg.regular(temp):
        raise _cfg.InstallError("跨卷恢复归档临时记录不是普通文件，已停止：{}".format(temp))
    raw = temp.read_bytes()
    if not raw:
        _ulk._unlink_verified_regular_file(temp, pending)
        return
    try:
        payload = _cfg._load_json_bytes(raw, "跨卷恢复归档临时记录")
    except (OSError, _cfg.InstallError, UnicodeError):
        if _pld._matches_file_digest(source, expected_hash):
            _ulk._unlink_verified_regular_file(temp, pending)
            return
        raise _cfg.InstallError("跨卷恢复归档临时记录损坏：{}".format(temp))
    if _parse_preserved_source_payload(prefix, payload) is None:
        if _pld._matches_file_digest(source, expected_hash):
            _ulk._unlink_verified_regular_file(temp, pending)
            return
        raise _cfg.InstallError("跨卷恢复归档临时记录格式不受支持：{}".format(temp))
    if _cfg.exists(record):
        if _cfg.regular(record) and record.read_bytes() == raw:
            _ulk._unlink_verified_regular_file(temp, pending)
            return
        raise _cfg.InstallError("跨卷恢复归档记录与临时记录冲突：{}".format(record))
    _fs.rename_exclusive(temp, record)
    _fs._fsync_dir_required(pending)


def _write_preserved_source_record(prefix: Path, pending: Path, payload: dict[str, object]) -> None:
    record = pending / _cfg.PRESERVED_SOURCE_RECORD
    temp = pending / _cfg.PRESERVED_SOURCE_TEMP_RECORD
    _cfg.write_new(temp, _cfg._encode_marker(payload), 0o600, sync=True)
    try:
        _fs.rename_exclusive(temp, record)
        _fs._fsync_dir_required(pending)
    except BaseException:
        if _cfg.exists(temp):
            with suppress(OSError, _cfg.InstallError):
                _ulk._unlink_verified_regular_file(temp, pending)
        raise


def _record_preserved_path(
    archive_root: Path,
    ext_path: Path,
    *,
    record_name: str,
    temp_name: str,
    label: str,
) -> None:
    rec_path = archive_root / record_name
    temp = archive_root / temp_name
    temp_entries: list[str] = []
    if _cfg.exists(temp):
        if not _cfg.regular(temp):
            raise _cfg.InstallError("{}临时记录不是普通文件：{}".format(label, temp))
        raw = temp.read_bytes()
        if raw:
            try:
                loaded_temp = _cfg._load_json_bytes(raw, "{}临时记录".format(label))
            except (OSError, _cfg.InstallError, UnicodeError):
                if raw.lstrip().startswith(b"["):
                    loaded_temp = None
                else:
                    raise _cfg.InstallError("{}临时记录损坏：{}".format(label, temp))
            if loaded_temp is None:
                _ulk._unlink_verified_regular_file(temp, archive_root)
            elif not isinstance(loaded_temp, list) or not all(
                isinstance(item, str) for item in loaded_temp
            ):
                raise _cfg.InstallError("{}临时记录格式不受支持：{}".format(label, temp))
            else:
                temp_entries = list(loaded_temp)
                _ulk._unlink_verified_regular_file(temp, archive_root)
        else:
            _ulk._unlink_verified_regular_file(temp, archive_root)
    entries: list[str] = []
    if _cfg.exists(rec_path) and _cfg.regular(rec_path):
        loaded = _cfg.read_json(rec_path, "{}记录".format(label))
        if not isinstance(loaded, list) or not all(isinstance(item, str) for item in loaded):
            raise _cfg.InstallError("{}记录格式不受支持：{}".format(label, rec_path))
        entries = list(loaded)
    entries.extend(item for item in temp_entries if item not in entries)
    ext_str = str(ext_path)
    if ext_str not in entries:
        entries.append(ext_str)
    _fs._fsync_dir_required(archive_root.parent)
    _fs._atomic_replace_bytes(
        temp,
        rec_path,
        json.dumps(entries, ensure_ascii=False).encode("utf-8"),
        archive_root,
    )


def _remove_preserved_path(
    archive_root: Path,
    ext_path: Path,
    *,
    record_name: str,
    temp_name: str,
    label: str,
) -> None:
    rec_path = archive_root / record_name
    temp = archive_root / temp_name
    if not _cfg.exists(rec_path):
        entries: list[Path] = []
    else:
        entries = _read_preserved_path_record(archive_root, record_name, label)
    if _cfg.exists(temp):
        if not _cfg.regular(temp):
            raise _cfg.InstallError("{}临时记录不是普通文件：{}".format(label, temp))
        raw = temp.read_bytes()
        try:
            loaded = _cfg._load_json_bytes(raw, "{}临时记录".format(label))
        except (OSError, _cfg.InstallError, UnicodeError):
            loaded = None
        if isinstance(loaded, list) and all(
            isinstance(item, str) and item for item in loaded
        ):
            entries = [Path(item) for item in loaded]
        _ulk._unlink_verified_regular_file(temp, archive_root)
    remaining = [str(path) for path in entries if path != ext_path]
    if len(remaining) == len(entries):
        return
    _fs._atomic_replace_bytes(
        temp,
        rec_path,
        json.dumps(remaining, ensure_ascii=False).encode("utf-8"),
        archive_root,
    )


def _record_external_preserved(archive_root: Path, ext_path: Path) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=_cfg.EXTERNAL_PRESERVED_RECORD,
        temp_name=_cfg.EXTERNAL_PRESERVED_TEMP_RECORD,
        label="外部保留路径",
    )


def _record_historical_external_preserved(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=_cfg.HISTORICAL_EXTERNAL_PRESERVED_RECORD,
        temp_name=_cfg.HISTORICAL_EXTERNAL_PRESERVED_TEMP_RECORD,
        label="历史保留路径",
    )


def _record_historical_external_pending(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=_cfg.HISTORICAL_EXTERNAL_PENDING_RECORD,
        temp_name=_cfg.HISTORICAL_EXTERNAL_PENDING_TEMP_RECORD,
        label="历史保留待提示路径",
    )


def _record_historical_external_reported(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=_cfg.HISTORICAL_EXTERNAL_REPORTED_RECORD,
        temp_name=_cfg.HISTORICAL_EXTERNAL_REPORTED_TEMP_RECORD,
        label="历史保留已提示路径",
    )


def _remove_historical_external_pending(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _remove_preserved_path(
        archive_root,
        ext_path,
        record_name=_cfg.HISTORICAL_EXTERNAL_PENDING_RECORD,
        temp_name=_cfg.HISTORICAL_EXTERNAL_PENDING_TEMP_RECORD,
        label="历史保留待提示路径",
    )


def _read_preserved_path_record(
    archive_root: Path,
    record_name: str,
    label: str,
) -> list[Path]:
    path = archive_root / record_name
    if not _cfg.exists(path):
        return []
    if not _cfg.regular(path):
        raise _cfg.InstallError("{}记录不是普通文件：{}".format(label, path))
    loaded = _cfg.read_json(path, "{}记录".format(label))
    if not isinstance(loaded, list) or not all(
        isinstance(item, str) and item for item in loaded
    ):
        raise _cfg.InstallError("{}记录格式不受支持：{}".format(label, path))
    return [Path(item) for item in loaded]


def _validated_preserved_path(prefix: Path, candidate: Path) -> Optional[Path]:
    if (
        not candidate.is_absolute()
        or ".." in candidate.parts
        or not candidate.is_relative_to(prefix)
        or not _cfg.exists(candidate)
    ):
        return None
    try:
        resolved_prefix = prefix.resolve()
        if not candidate.resolve().is_relative_to(resolved_prefix):
            return None
        _cfg.safe_parent_chain(prefix, candidate.parent)
    except (OSError, RuntimeError, _cfg.InstallError):
        return None
    return candidate if _cfg.regular(candidate) else None


def _conflict_delivery_directory(prefix: Path) -> Path:
    directory = prefix / _cfg.BASE / _cfg.PRESERVED_DIR
    _cfg.safe_parent_chain(prefix, directory.parent)
    if _cfg.exists(directory):
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or _cfg.reparse_point(info)
        ):
            raise _cfg.InstallError(
                "冲突提示记录目录不是普通目录：{}".format(directory)
            )
    else:
        directory.mkdir(mode=0o700)
        if sys.platform != "win32":
            os.chmod(directory, 0o700)
        _fs._fsync_dir_required(directory.parent)
    return directory


def _read_conflict_delivery_entries(
    prefix: Path,
    record_name: str,
    label: str,
) -> list[dict[str, object]]:
    # Reading must never create the delivery directory on clean maintenance runs.
    if not _cfg.exists(prefix / _cfg.BASE / _cfg.PRESERVED_DIR / record_name):
        return []
    directory = _conflict_delivery_directory(prefix)
    return_path = directory / record_name
    if not _cfg.exists(return_path):
        return []
    if not _cfg.regular(return_path):
        raise _cfg.InstallError("{}不是普通文件：{}".format(label, return_path))
    loaded = _cfg.read_json(return_path, label)
    if not isinstance(loaded, dict) or set(loaded) != {"schema", "entries"}:
        raise _cfg.InstallError("{}格式不受支持：{}".format(label, return_path))
    schema = loaded.get("schema")
    if type(schema) is not int or schema not in {1, 2}:
        raise _cfg.InstallError("{}版本不受支持：{}".format(label, return_path))
    entries = loaded["entries"]
    if not isinstance(entries, list):
        raise _cfg.InstallError("{}条目损坏：{}".format(label, return_path))
    v1_keys = {"path", "relative", "hash"}
    v2_keys = v1_keys | {
        "transaction_id",
        "retained_root",
        "role",
        "slot",
        "original_hash",
    }
    checked: list[dict[str, object]] = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != (v1_keys if schema == 1 else v2_keys):
            raise _cfg.InstallError("{}条目格式不受支持：{}".format(label, return_path))
        path = entry.get("path")
        relative = entry.get("relative")
        expected_hash = entry.get("hash")
        if (
            not isinstance(path, str)
            or not path
            or not isinstance(relative, (str, type(None)))
            or not isinstance(expected_hash, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
        ):
            raise _cfg.InstallError("{}条目字段损坏：{}".format(label, return_path))
        if relative is not None:
            rel_path = Path(relative)
            if (
                not relative
                or rel_path.is_absolute()
                or ".." in rel_path.parts
            ):
                raise _cfg.InstallError("{}相对路径越界：{}".format(label, return_path))
        normalized: dict[str, object] = {
            "path": path,
            "relative": relative,
            "hash": expected_hash,
            "transaction_id": None,
            "retained_root": None,
            "role": "unknown",
            "slot": None,
            "original_hash": None,
        }
        if schema == 2:
            transaction_id = entry.get("transaction_id")
            retained_root = entry.get("retained_root")
            role = entry.get("role")
            slot = entry.get("slot")
            original_hash = entry.get("original_hash")
            if (
                not (
                    transaction_id is None
                    or (
                        isinstance(transaction_id, str)
                        and 0 < len(transaction_id) <= 128
                        and re.fullmatch(r"[A-Za-z0-9_.-]+", transaction_id) is not None
                    )
                )
                or not isinstance(retained_root, (str, type(None)))
                or not isinstance(role, str)
                or role not in _cfg.CONFLICT_ROLES
                or not isinstance(slot, (str, type(None)))
                or not (
                    original_hash is None
                    or (
                        isinstance(original_hash, str)
                        and re.fullmatch(r"[0-9a-f]{64}", original_hash) is not None
                    )
                )
            ):
                raise _cfg.InstallError("{}条目字段损坏：{}".format(label, return_path))
            if retained_root is not None:
                retained_path = Path(retained_root)
                if not retained_root or not retained_path.is_absolute() or ".." in retained_path.parts:
                    raise _cfg.InstallError("{}事务根路径越界：{}".format(label, return_path))
            if slot is not None:
                slot_path = Path(slot)
                if not slot or slot_path.is_absolute() or ".." in slot_path.parts:
                    raise _cfg.InstallError("{}槽位路径越界：{}".format(label, return_path))
            normalized.update(
                transaction_id=transaction_id,
                retained_root=retained_root,
                role=role,
                slot=slot,
                original_hash=original_hash,
            )
        checked.append(normalized)
    return checked


def _write_conflict_delivery_entries(
    prefix: Path,
    record_name: str,
    temp_name: str,
    entries: list[dict[str, object]],
    label: str,
) -> None:
    directory = _conflict_delivery_directory(prefix)
    destination = directory / record_name
    temporary = directory / temp_name
    legacy_only = all(entry.get("transaction_id") is None for entry in entries)
    stored: list[dict[str, object]] = []
    for entry in entries:
        if legacy_only:
            stored.append(
                {
                    "path": entry["path"],
                    "relative": entry.get("relative"),
                    "hash": entry["hash"],
                }
            )
        else:
            full: dict[str, object] = {
                "path": entry["path"],
                "relative": entry.get("relative"),
                "hash": entry["hash"],
                "transaction_id": entry.get("transaction_id"),
                "retained_root": entry.get("retained_root"),
                "role": entry.get("role", "unknown"),
                "slot": entry.get("slot"),
                "original_hash": entry.get("original_hash"),
            }
            stored.append(full)
    data = json.dumps(
        {"schema": 1 if legacy_only else 2, "entries": stored},
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    if _cfg.exists(temporary):
        if not _cfg.regular(temporary):
            raise _cfg.InstallError("{}临时记录不是普通文件：{}".format(label, temporary))
        _ulk._unlink_verified_regular_file(temporary, directory)
    _fs._atomic_replace_bytes(temporary, destination, data, directory)


def _conflict_delivery_entry_key(
    entry: dict[str, object],
) -> tuple[object, ...]:
    return (
        entry.get("transaction_id"),
        entry.get("retained_root"),
        entry.get("role"),
        entry.get("slot"),
        str(entry["path"]),
        entry["relative"] if isinstance(entry.get("relative"), str) else None,
        str(entry["hash"]),
        entry.get("original_hash"),
    )


def _conflict_delivery_logical_key(
    entry: dict[str, object],
) -> tuple[object, ...]:
    return (
        entry.get("transaction_id"),
        str(entry["path"]),
        entry["relative"] if isinstance(entry.get("relative"), str) else None,
        entry.get("slot"),
    )


def _read_conflict_transaction_id(root: Path) -> Optional[str]:
    marker = root / ".preserved-concurrent-edit" / _cfg.CONFLICT_DELIVERY_TX_RECORD
    try:
        if not _cfg.exists(marker) or not _cfg.regular(marker):
            return None
        loaded = _cfg.read_json(marker, "冲突事务标识")
    except (OSError, _cfg.InstallError, UnicodeError):
        return None
    if (
        isinstance(loaded, dict)
        and set(loaded) == {"schema", "transaction_id"}
        and type(loaded.get("schema")) is int
        and loaded.get("schema") == 1
    ):
        transaction_id = loaded["transaction_id"]
        if (
            isinstance(transaction_id, str)
            and 0 < len(transaction_id) <= 128
            and re.fullmatch(r"[A-Za-z0-9_.-]+", transaction_id) is not None
        ):
            return transaction_id
    return None


def _ensure_conflict_transaction_id(
    pending: Path,
    journal: "Optional[_cfg._Journal]" = None,
    *,
    write_marker: bool = True,
    preferred: Optional[str] = None,
) -> str:
    existing = _read_conflict_transaction_id(pending)
    if existing is not None:
        return existing
    transaction_id = preferred
    if transaction_id is None and journal is not None:
        transaction_id = journal.backup_id
    if transaction_id is None:
        with suppress(OSError, _cfg.InstallError, UnicodeError):
            transaction_id = _pld._parse_journal(pending).backup_id
    if transaction_id is None:
        transaction_id = uuid.uuid4().hex
    if write_marker and _cfg.exists(pending):
        conflict_root = pending / ".preserved-concurrent-edit"
        _cfg.safe_parent_chain(pending, conflict_root)
        if not _cfg.exists(conflict_root):
            conflict_root.mkdir(mode=0o700)
            if sys.platform != "win32":
                os.chmod(conflict_root, 0o700)
        marker = conflict_root / _cfg.CONFLICT_DELIVERY_TX_RECORD
        temporary = conflict_root / _cfg.CONFLICT_DELIVERY_TX_TEMP_RECORD
        if _cfg.exists(temporary):
            if not _cfg.regular(temporary):
                raise _cfg.InstallError("冲突事务标识临时记录不是普通文件：{}".format(temporary))
            temporary.unlink()
        _fs._atomic_replace_bytes(
            temporary,
            marker,
            json.dumps({"schema": 1, "transaction_id": transaction_id}).encode("utf-8"),
            conflict_root,
        )
    return transaction_id


_ARCHIVE_COLLISION_SUFFIX = re.compile(r"-[0-9a-f]{32}\Z")


def _matches_receipt_bytes(raw: bytes, old_files: dict[str, str]) -> bool:
    if len(raw) > 1024 * 1024:
        return False
    try:
        return _pld._checked_receipt_object(_cfg._load_json_bytes(raw, "安装清单")) == old_files
    except (OSError, _cfg.InstallError, UnicodeError, ValueError):
        return False


def _matches_canonical_receipt_hash(raw: bytes, expected_canonical_hash: str) -> bool:
    if len(raw) > 1024 * 1024:
        return False
    try:
        files = _pld._checked_receipt_object(_cfg._load_json_bytes(raw, "安装清单"))
    except (OSError, _cfg.InstallError, UnicodeError, ValueError):
        return False
    return _cfg.digest(_pld.receipt_bytes(files)) == expected_canonical_hash


def _managed_slot_for_archived_relative(
    rel: Path,
    old_files: Optional[dict[str, str]] = None,
) -> Optional[str]:
    launcher_key = _cfg.LAUNCHER.as_posix()
    receipt_key = _cfg.RECEIPT.as_posix()

    def match_slot(cand: Path) -> Optional[str]:
        if old_files is not None:
            if cand == _cfg.LAUNCHER and launcher_key in old_files:
                return launcher_key
            if cand in {Path(_cfg.RECEIPT.name), _cfg.RECEIPT}:
                return receipt_key
            base_cand = (_cfg.BASE / cand).as_posix()
            if base_cand in old_files:
                return base_cand
            direct_cand = cand.as_posix()
            if direct_cand in old_files:
                return direct_cand
            return None
        if cand == _cfg.LAUNCHER:
            return launcher_key
        if cand in {Path(_cfg.RECEIPT.name), _cfg.RECEIPT}:
            return receipt_key
        if cand.is_relative_to(Path(_cfg.APP.name)):
            return (_cfg.BASE / cand).as_posix()
        return None

    matched = match_slot(rel)
    if matched is not None or _ARCHIVE_COLLISION_SUFFIX.search(rel.name) is None:
        return matched
    stripped_name = _ARCHIVE_COLLISION_SUFFIX.sub("", rel.name)
    if (
        not stripped_name
        or stripped_name in {".", ".."}
        or "/" in stripped_name
        or "\\" in stripped_name
    ):
        return None
    try:
        stripped_rel = rel.with_name(stripped_name)
    except ValueError:
        return None
    return match_slot(stripped_rel)


def _classify_conflict_file(
    path: Path,
    *,
    prefix: Path,
    pending: Path,
    old_files: Optional[dict[str, str]],
    is_live: bool,
    raw: Optional[bytes] = None,
) -> tuple[str, Optional[str], Optional[str]]:
    """Return (role, slot, original_hash) for one conflict-related file."""
    if old_files is None:
        return "unknown", None, None
    slot: Optional[str] = None
    receipt_key = _cfg.RECEIPT.as_posix()
    launcher_key = _cfg.LAUNCHER.as_posix()
    conflict_root = pending / ".preserved-concurrent-edit"

    if is_live:
        if path.is_relative_to(prefix):
            candidate = path.relative_to(prefix).as_posix()
            if candidate in old_files or candidate == receipt_key:
                slot = candidate
    elif path.is_relative_to(conflict_root):
        slot = _managed_slot_for_archived_relative(
            path.relative_to(conflict_root),
            old_files,
        )
    elif launcher_key in old_files and (
        path.name == _cfg.LAUNCHER.name
        or (
            _ARCHIVE_COLLISION_SUFFIX.search(path.name) is not None
            and _ARCHIVE_COLLISION_SUFFIX.sub("", path.name) == _cfg.LAUNCHER.name
        )
    ):
        slot = launcher_key
    if slot is None:
        return "unknown", None, None
    read_fallback_role = "current_edit" if is_live else "preserved_edit"
    original_hash: Optional[str] = (
        _cfg.digest(_pld.receipt_bytes(old_files))
        if slot == receipt_key
        else old_files.get(slot)
    )
    if raw is None:
        try:
            if not _cfg.regular(path):
                return read_fallback_role, slot, original_hash
            data = path.read_bytes()
        except OSError:
            return read_fallback_role, slot, original_hash
    else:
        data = raw
    if slot == receipt_key:
        matches_original = _matches_receipt_bytes(data, old_files)
    else:
        matches_original = original_hash is not None and _cfg.digest(data) == original_hash
    if is_live:
        role = "current_reference" if matches_original else "current_edit"
    else:
        role = "original_reference" if matches_original else "preserved_edit"
    return role, slot, original_hash


def _stage_conflict_delivery(
    prefix: Path,
    pending: Path,
    paths: list[Path],
    *,
    transaction_id: Optional[str] = None,
    metadata: Optional[dict[Path, tuple[str, Optional[str], Optional[str]]]] = None,
    old_files: Optional[dict[str, str]] = None,
    live_paths: Optional[set[Path]] = None,
) -> list[dict[str, object]]:
    validated: list[tuple[Path, Path]] = []
    internal_present = False
    for path in paths:
        valid = _validated_preserved_path(prefix, path)
        if valid is None:
            continue
        validated.append((path, valid))
        if valid.is_relative_to(pending):
            internal_present = True
    if not validated:
        return []
    if transaction_id is None:
        transaction_id = _ensure_conflict_transaction_id(
            pending,
            write_marker=internal_present,
        )
    elif internal_present and _read_conflict_transaction_id(pending) is None:
        _ensure_conflict_transaction_id(
            pending,
            write_marker=True,
            preferred=transaction_id,
        )
    meta = metadata or {}
    entries: list[dict[str, object]] = []
    seen: set[tuple[object, ...]] = set()
    for original, valid in validated:
        raw = valid.read_bytes()
        file_hash = _cfg.digest(raw)
        relative: Optional[str] = None
        if valid.is_relative_to(pending):
            relative = valid.relative_to(pending).as_posix()
        if old_files is not None:
            is_live = live_paths is not None and (
                original in live_paths or valid in live_paths
            )
            role, slot, original_hash = _classify_conflict_file(
                valid,
                prefix=prefix,
                pending=pending,
                old_files=old_files,
                is_live=is_live,
                raw=raw,
            )
        else:
            role, slot, original_hash = meta.get(
                original,
                meta.get(valid, ("unknown", None, None)),
            )
            if (
                isinstance(original_hash, str)
                and slot != _cfg.RECEIPT.as_posix()
                and file_hash != original_hash
            ):
                if role == "original_reference":
                    role = "preserved_edit"
                elif role == "current_reference":
                    role = "current_edit"
            elif (
                isinstance(original_hash, str)
                and slot == _cfg.RECEIPT.as_posix()
                and not _matches_canonical_receipt_hash(raw, original_hash)
            ):
                if role == "original_reference":
                    role = "preserved_edit"
                elif role == "current_reference":
                    role = "current_edit"
        entry: dict[str, object] = {
            "path": str(valid),
            "relative": relative,
            "hash": file_hash,
            "transaction_id": transaction_id,
            "retained_root": None,
            "role": role,
            "slot": slot,
            "original_hash": original_hash,
        }
        logical = _conflict_delivery_logical_key(entry)
        if logical in seen:
            continue
        seen.add(logical)
        entries.append(entry)
    if not entries:
        return []
    existing = _read_conflict_delivery_entries(
        prefix,
        _cfg.CONFLICT_DELIVERY_PENDING_RECORD,
        "冲突待提示记录",
    )
    merged = list(existing)
    positions = {
        _conflict_delivery_logical_key(entry): index
        for index, entry in enumerate(merged)
    }
    for entry in entries:
        logical = _conflict_delivery_logical_key(entry)
        if logical in positions:
            # Re-staging the same transaction refreshes the record and clears any
            # destination bound by an interrupted earlier retirement attempt.
            merged[positions[logical]] = entry
        else:
            positions[logical] = len(merged)
            merged.append(entry)
    _write_conflict_delivery_entries(
        prefix,
        _cfg.CONFLICT_DELIVERY_PENDING_RECORD,
        _cfg.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
        merged,
        "冲突待提示记录",
    )
    return entries


def _bind_conflict_delivery_destination(
    prefix: Path,
    destination: Path,
    transaction_id: str,
) -> None:
    if not _cfg.exists(prefix / _cfg.BASE / _cfg.PRESERVED_DIR / _cfg.CONFLICT_DELIVERY_PENDING_RECORD):
        return
    entries = _read_conflict_delivery_entries(
        prefix,
        _cfg.CONFLICT_DELIVERY_PENDING_RECORD,
        "冲突待提示记录",
    )
    changed = False
    for entry in entries:
        if (
            entry.get("transaction_id") == transaction_id
            and isinstance(entry.get("relative"), str)
            and entry.get("retained_root") != str(destination)
        ):
            entry["retained_root"] = str(destination)
            changed = True
    if changed:
        _write_conflict_delivery_entries(
            prefix,
            _cfg.CONFLICT_DELIVERY_PENDING_RECORD,
            _cfg.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
            entries,
            "冲突待提示记录",
        )


def _retained_conflict_roots(prefix: Path) -> list[Path]:
    roots: list[Path] = []
    base = prefix / _cfg.BASE
    root_candidates = {
        base,
        prefix / _cfg.BASE / _cfg.PRESERVED_DIR,
        prefix / _cfg.BASE / _cfg.BACKUPS,
        base.parent,
    }
    for root in sorted(root_candidates, key=str):
        if not root.is_relative_to(prefix) or not _cfg.exists(root):
            continue
        with suppress(OSError, _cfg.InstallError):
            _cfg.safe_parent_chain(prefix, root)
            info = root.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or _cfg.reparse_point(info)
            ):
                continue
            for entry in root.iterdir():
                if entry == base or (
                    _cfg.CLEANUP_UUID_NAME.fullmatch(entry.name) is not None
                    or _cfg.PRESERVED_UUID_NAME.fullmatch(entry.name) is not None
                    or entry.name == _cfg.TRANSACTION
                ):
                    entry_info = entry.lstat()
                    if (
                        stat.S_ISDIR(entry_info.st_mode)
                        and not stat.S_ISLNK(entry_info.st_mode)
                        and not _cfg.reparse_point(entry_info)
                    ):
                        roots.append(entry)
    return roots


def _root_owned_by_transaction(prefix: Path, root: Path, transaction_id: str) -> bool:
    try:
        _cfg.safe_parent_chain(prefix, root)
        info = root.lstat()
    except (OSError, _cfg.InstallError):
        return False
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
        return False
    return _read_conflict_transaction_id(root) == transaction_id


def _entry_role_inconsistent_with_hash(entry: dict[str, object]) -> bool:
    original_hash = entry.get("original_hash")
    return (
        entry.get("role") in {"original_reference", "current_reference"}
        and isinstance(original_hash, str)
        and entry.get("slot") != _cfg.RECEIPT.as_posix()
        and str(entry["hash"]) != original_hash
    )


def _resolve_conflict_delivery_entry(
    prefix: Path,
    entry: dict[str, object],
) -> _cfg._ConflictDeliveryResolution:
    expected_hash = str(entry["hash"])
    original = Path(str(entry["path"]))
    transaction_id = entry.get("transaction_id")
    retained_root_raw = entry.get("retained_root")
    relative_raw = entry.get("relative")
    original_hash = entry.get("original_hash")

    if isinstance(transaction_id, str) and isinstance(relative_raw, str):
        relative = Path(relative_raw)
        owned_roots: list[Path] = []
        if isinstance(retained_root_raw, str):
            retained_root = Path(retained_root_raw)
            if (
                retained_root.is_absolute()
                and ".." not in retained_root.parts
                and retained_root.is_relative_to(prefix)
                and _cfg.exists(retained_root)
                and _root_owned_by_transaction(prefix, retained_root, transaction_id)
            ):
                owned_roots.append(retained_root)
        for root in _retained_conflict_roots(prefix):
            if root not in owned_roots and _root_owned_by_transaction(prefix, root, transaction_id):
                owned_roots.append(root)
        if not owned_roots:
            missing_path = (
                Path(retained_root_raw) / relative
                if isinstance(retained_root_raw, str)
                else original
            )
            return _cfg._ConflictDeliveryResolution("missing", missing_path)
        if len(owned_roots) > 1:
            candidates = tuple(
                root / relative for root in owned_roots if _cfg.exists(root / relative)
            )
            return _cfg._ConflictDeliveryResolution(
                "ambiguous",
                candidates=candidates or tuple(owned_roots),
            )
        candidate = owned_roots[0] / relative
        resolved = _validated_preserved_path(prefix, candidate)
        if resolved is None:
            return _cfg._ConflictDeliveryResolution("missing", candidate)
        if _entry_role_inconsistent_with_hash(entry):
            return _cfg._ConflictDeliveryResolution("changed", resolved)
        if _pld._matches_file_digest(resolved, expected_hash):
            return _cfg._ConflictDeliveryResolution("matched", resolved)
        return _cfg._ConflictDeliveryResolution("changed", resolved)

    if isinstance(transaction_id, str):
        resolved = _validated_preserved_path(prefix, original)
        if resolved is None:
            return _cfg._ConflictDeliveryResolution("missing", original)
        try:
            live_bytes = resolved.read_bytes()
        except OSError:
            return _cfg._ConflictDeliveryResolution("missing", original)
        if _entry_role_inconsistent_with_hash(entry):
            return _cfg._ConflictDeliveryResolution("changed", resolved)
        role = entry.get("role")
        if (
            entry.get("slot") == _cfg.RECEIPT.as_posix()
            and role == "current_reference"
            and isinstance(original_hash, str)
        ):
            if _matches_canonical_receipt_hash(live_bytes, original_hash):
                return _cfg._ConflictDeliveryResolution("matched", resolved)
            return _cfg._ConflictDeliveryResolution("changed", resolved)
        live_hash = _cfg.digest(live_bytes)
        if live_hash == expected_hash:
            return _cfg._ConflictDeliveryResolution("matched", resolved)
        if role == "current_edit" and isinstance(original_hash, str):
            if entry.get("slot") == _cfg.RECEIPT.as_posix():
                if _matches_canonical_receipt_hash(live_bytes, original_hash):
                    return _cfg._ConflictDeliveryResolution("restored_original", resolved)
            elif live_hash == original_hash:
                return _cfg._ConflictDeliveryResolution("restored_original", resolved)
        return _cfg._ConflictDeliveryResolution("changed", resolved)

    resolved = _validated_preserved_path(prefix, original)
    if resolved is not None:
        if _pld._matches_file_digest(resolved, expected_hash):
            return _cfg._ConflictDeliveryResolution("matched", resolved)
        return _cfg._ConflictDeliveryResolution("changed", resolved)
    if not isinstance(relative_raw, str) or not relative_raw:
        return _cfg._ConflictDeliveryResolution("missing", original)
    relative = Path(relative_raw)
    candidate_roots: list[tuple[Path, Optional[Path]]] = []
    seen_roots: set[Path] = set()
    base = prefix / _cfg.BASE
    for retained_root in _retained_conflict_roots(prefix):
        if retained_root == base or retained_root in seen_roots:
            continue
        seen_roots.add(retained_root)
        # Schema 1 entries belong only to un-marked/pre-v2 retained conflict roots.
        if _read_conflict_transaction_id(retained_root) is not None:
            continue
        found = _validated_preserved_path(prefix, retained_root / relative)
        if (
            found is not None
            or _cfg.exists(retained_root / ".preserved-concurrent-edit")
            or (
                _cfg.PRESERVED_UUID_NAME.fullmatch(retained_root.name) is not None
                and _cfg.exists(retained_root / _cfg.JOURNAL)
            )
        ):
            candidate_roots.append((retained_root, found))
    if not candidate_roots:
        return _cfg._ConflictDeliveryResolution("missing", original)
    if len(candidate_roots) > 1:
        candidates = tuple(
            found
            if found is not None
            else (
                root / relative
                if _cfg.exists(root / relative)
                else (
                    root / ".preserved-concurrent-edit"
                    if _cfg.exists(root / ".preserved-concurrent-edit")
                    else root
                )
            )
            for root, found in candidate_roots
        )
        return _cfg._ConflictDeliveryResolution("ambiguous", candidates=candidates)
    only_root, only_found = candidate_roots[0]
    if only_found is None:
        return _cfg._ConflictDeliveryResolution("missing", only_root / relative)
    try:
        if not _cfg.regular(only_found):
            return _cfg._ConflictDeliveryResolution("missing", only_found)
        observed_hash = _cfg.digest(only_found.read_bytes())
    except OSError:
        return _cfg._ConflictDeliveryResolution("missing", only_found)
    if observed_hash == expected_hash:
        return _cfg._ConflictDeliveryResolution(
            "unverified_legacy",
            only_found,
            observed_hash=observed_hash,
        )
    return _cfg._ConflictDeliveryResolution(
        "unverified_legacy_mismatch",
        only_found,
        observed_hash=observed_hash,
    )


_CONFLICT_ROLE_LABELS = {
    "current_edit": "现行受管文件（登记时已修改）",
    "preserved_edit": "归档编辑",
    "original_reference": "归档副本（登记时与原清单一致）",
    "current_reference": "现行受管文件（登记时与原清单一致）",
    "unknown": "恢复目录附带文件",
}


def _conflict_delivery_role_label(entry: dict[str, object]) -> str:
    role = entry.get("role")
    if role == "unknown" and not isinstance(entry.get("transaction_id"), str):
        return "冲突相关副本"
    return _CONFLICT_ROLE_LABELS.get(str(role), "冲突相关副本")


def _conflict_delivery_matched_message(entry: dict[str, object], path: Path) -> str:
    role = entry.get("role")
    if role == "current_edit":
        return "本轮冲突的现行受管文件编辑位于：{}".format(path)
    if role == "preserved_edit":
        return "本轮冲突的归档编辑已保留至：{}".format(path)
    if role == "original_reference":
        return "本轮冲突对应的原始清单参考副本（未被修改）已保留至：{}".format(path)
    if role == "current_reference":
        return "本轮冲突涉及的现行受管文件（内容与原清单一致）：{}".format(path)
    if role == "unknown" and isinstance(entry.get("transaction_id"), str):
        return "恢复目录中的附带未知文件（与受管清单无关）已原样保留至：{}".format(path)
    return "本轮冲突的相关副本已保留至：{}".format(path)


def _replay_conflict_deliveries(prefix: Path) -> None:
    pending_path = (
        prefix
        / _cfg.BASE
        / _cfg.PRESERVED_DIR
        / _cfg.CONFLICT_DELIVERY_PENDING_RECORD
    )
    reported_path = (
        prefix
        / _cfg.BASE
        / _cfg.PRESERVED_DIR
        / _cfg.CONFLICT_DELIVERY_REPORTED_RECORD
    )
    if not _cfg.exists(pending_path):
        if _cfg.exists(reported_path):
            _ulk._unlink_verified_regular_file(
                reported_path,
                reported_path.parent,
            )
        return
    if _cfg.exists(prefix / _cfg.BASE / _cfg.TRANSACTION):
        return
    pending = _read_conflict_delivery_entries(
        prefix,
        _cfg.CONFLICT_DELIVERY_PENDING_RECORD,
        "冲突待提示记录",
    )
    if not pending:
        if _cfg.exists(reported_path):
            _ulk._unlink_verified_regular_file(
                reported_path,
                reported_path.parent,
            )
        _ulk._unlink_verified_regular_file(pending_path, pending_path.parent)
        return
    reported = _read_conflict_delivery_entries(
        prefix,
        _cfg.CONFLICT_DELIVERY_REPORTED_RECORD,
        "冲突已提示记录",
    )
    reported_keys = {
        _conflict_delivery_entry_key(entry) for entry in reported
    }
    unresolved: list[dict[str, object]] = []
    printed: set[str] = set()

    def emit(message: str) -> None:
        if message not in printed:
            printed.add(message)
            print(message, file=sys.stderr, flush=True)

    for entry in pending:
        key = _conflict_delivery_entry_key(entry)
        if key in reported_keys:
            continue
        resolution = _resolve_conflict_delivery_entry(prefix, entry)
        if resolution.status == "matched" and resolution.path is not None:
            emit(_conflict_delivery_matched_message(entry, resolution.path))
        elif resolution.status == "restored_original" and resolution.path is not None:
            emit("本轮冲突涉及的现行受管文件已恢复为原清单内容：{}".format(resolution.path))
        elif (
            resolution.status in {"unverified_legacy", "unverified_legacy_mismatch"}
            and resolution.path is not None
        ):
            observed_hash = resolution.observed_hash or str(entry["hash"])
            candidate_record: dict[str, object] = {
                "path": str(resolution.path),
                "relative": None,
                "hash": observed_hash,
                "transaction_id": None,
                "retained_root": None,
                "role": "unknown",
                "slot": None,
                "original_hash": None,
            }
            candidate_key = _conflict_delivery_entry_key(candidate_record)
            if candidate_key not in reported_keys:
                if resolution.status == "unverified_legacy":
                    emit(
                        "找到内容相符的旧格式副本，无法确认所属轮次，已保留索引待人工核对：{}".format(
                            resolution.path
                        )
                    )
                else:
                    emit(
                        "发现旧格式候选，内容与登记摘要不符，无法确认所属轮次，已保留索引待人工核对：{}".format(
                            resolution.path
                        )
                    )
                reported.append(candidate_record)
                reported_keys.add(candidate_key)
            unresolved.append(entry)
            continue
        else:
            if resolution.status == "changed" and resolution.path is not None:
                emit(
                    "本轮{}内容较登记时已变化，已保留索引待人工核对：{}".format(
                        _conflict_delivery_role_label(entry),
                        resolution.path,
                    )
                )
            elif resolution.status == "ambiguous":
                emit(
                    "存在多个候选冲突归档，无法自动确认归属，已保留索引待人工核对：{}".format(
                        "、".join(str(p) for p in resolution.candidates)
                    )
                )
            else:
                emit(
                    "冲突归档原路径已移动且未找到匹配副本，已保留索引待人工核对：{}".format(
                        resolution.path or entry["path"]
                    )
                )
            unresolved.append(entry)
            continue
        reported.append(entry)
        reported_keys.add(key)
    _write_conflict_delivery_entries(
        prefix,
        _cfg.CONFLICT_DELIVERY_REPORTED_RECORD,
        _cfg.CONFLICT_DELIVERY_REPORTED_TEMP_RECORD,
        reported,
        "冲突已提示记录",
    )
    if unresolved:
        _write_conflict_delivery_entries(
            prefix,
            _cfg.CONFLICT_DELIVERY_PENDING_RECORD,
            _cfg.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
            unresolved,
            "冲突待提示记录",
        )
        return
    _ulk._unlink_verified_regular_file(reported_path, reported_path.parent)
    _ulk._unlink_verified_regular_file(pending_path, pending_path.parent)


def _read_external_preserved_records(
    prefix: Path,
    root: Path,
    *,
    unattributed_historical: Optional[list[Path]] = None,
    historical_conflicts: Optional[list[Path]] = None,
) -> list[Path]:
    rec_path = root / ".preserved-concurrent-edit" / _cfg.EXTERNAL_PRESERVED_RECORD
    loaded: list[object] = []
    if _cfg.exists(rec_path) and _cfg.regular(rec_path):
        try:
            parsed = _cfg.read_json(rec_path, "外部保留路径记录")
            if isinstance(parsed, list):
                loaded = parsed
        except (OSError, _cfg.InstallError, UnicodeError):
            pass
    historical_paths: set[Path] = set()
    historical_output = unattributed_historical
    conflict_root = root / ".preserved-concurrent-edit"
    current_historical_paths = set(
        _read_preserved_path_record(
            conflict_root,
            _cfg.HISTORICAL_EXTERNAL_PRESERVED_RECORD,
            "历史保留路径",
        )
    )
    reported_historical_paths = set(
        _read_preserved_path_record(
            conflict_root,
            _cfg.HISTORICAL_EXTERNAL_REPORTED_RECORD,
            "历史保留已提示路径",
        )
    )
    pending_historical_paths = set(
        _read_preserved_path_record(
            conflict_root,
            _cfg.HISTORICAL_EXTERNAL_PENDING_RECORD,
            "历史保留待提示路径",
        )
    )
    historical_paths.update(current_historical_paths)
    historical_roots = {
        prefix / _cfg.BASE / _cfg.PRESERVED_DIR,
        prefix / _cfg.BACKUPS if _cfg.WINDOWS else (prefix / _cfg.BASE).parent,
    }
    for historical_root in historical_roots:
        if not _cfg.exists(historical_root):
            continue
        with suppress(OSError, _cfg.InstallError):
            _cfg.safe_parent_chain(prefix, historical_root)
            for retained in historical_root.iterdir():
                if _cfg.PRESERVED_UUID_NAME.fullmatch(retained.name) is None:
                    continue
                retained_info = retained.lstat()
                if (
                    not stat.S_ISDIR(retained_info.st_mode)
                    or stat.S_ISLNK(retained_info.st_mode)
                    or _cfg.reparse_point(retained_info)
                ):
                    continue
                for record_name in (
                    _cfg.EXTERNAL_PRESERVED_RECORD,
                    _cfg.HISTORICAL_EXTERNAL_PRESERVED_RECORD,
                ):
                    historical_record = (
                        retained / ".preserved-concurrent-edit" / record_name
                    )
                    if historical_record == rec_path or not _cfg.regular(historical_record):
                        continue
                    try:
                        historical_loaded = _cfg.read_json(
                            historical_record,
                            "已处理冲突归档记录",
                        )
                    except (OSError, _cfg.InstallError, UnicodeError):
                        continue
                    if not isinstance(historical_loaded, list):
                        continue
                    historical_paths.update(
                        Path(raw)
                        for raw in historical_loaded
                        if (
                            isinstance(raw, str)
                            and raw
                            and Path(raw).is_absolute()
                            and ".." not in Path(raw).parts
                        )
                    )
    found: list[Path] = []
    seen: set[Path] = set()

    def add_path(cand: Path, *, exclude_historical: bool = False) -> Optional[Path]:
        if (
            cand in seen
            or (exclude_historical and cand in historical_paths)
        ):
            return None
        valid = _validated_preserved_path(prefix, cand)
        if valid is None:
            return None
        seen.add(valid)
        found.append(valid)
        return valid

    old_pending = prefix / _cfg.BASE / _cfg.TRANSACTION
    explicit_current_paths: set[Path] = set()
    for raw in loaded:
        if not isinstance(raw, str) or not raw:
            continue
        cand = Path(raw)
        if not cand.is_absolute():
            continue
        resolved = add_path(cand)
        if resolved is not None:
            explicit_current_paths.add(resolved)
        if not _cfg.exists(cand) and old_pending != root:
            try:
                rel = cand.relative_to(old_pending)
            except ValueError:
                pass
            else:
                resolved = add_path(root / rel)
                if resolved is not None:
                    explicit_current_paths.add(resolved)

    if historical_conflicts is not None:
        for path in current_historical_paths - explicit_current_paths:
            if (
                (validated := _validated_preserved_path(prefix, path)) is not None
                and validated not in historical_conflicts
            ):
                historical_conflicts.append(validated)

    if historical_output is not None:
        for candidate in (
            pending_historical_paths | current_historical_paths
        ) - reported_historical_paths - explicit_current_paths:
            resolved = _validated_preserved_path(prefix, candidate)
            if (
                resolved is not None
                and resolved not in historical_output
            ):
                historical_output.append(resolved)

    # Older interrupted candidates could move the source on its own volume
    # before persisting the external path record. Discover those named archive
    # entries from the moved transaction root and the two launcher preserve roots.
    scan_roots = (root, prefix / _cfg.BIN_PRESERVED_DIR, prefix / _cfg.LAUNCHER.parent / _cfg.BIN_PRESERVED_DIR)
    for scan_root in scan_roots:
        if not _cfg.exists(scan_root) or not scan_root.is_dir():
            continue
        with suppress(OSError):
            for directory, _, _ in os.walk(scan_root, followlinks=False):
                dir_path = Path(directory)
                if _cfg.PRESERVED_UUID_NAME.fullmatch(dir_path.name) is None:
                    continue
                for candidate in (dir_path / _cfg.LAUNCHER, dir_path / _cfg.LAUNCHER.name):
                    if candidate in seen:
                        continue
                    if candidate in historical_paths:
                        continue
                    if candidate.is_relative_to(root):
                        add_path(candidate)
                        continue
                    if root == old_pending and _cfg.exists(conflict_root):
                        if (
                            historical_output is not None
                            and candidate not in historical_output
                            and _cfg.exists(candidate)
                            and _cfg.regular(candidate)
                        ):
                            historical_output.append(candidate)
                        continue
                    add_path(candidate, exclude_historical=True)
    return found


def _has_valid_pending_conflict_delivery(prefix: Path) -> bool:
    preserved_dir = prefix / _cfg.BASE / _cfg.PRESERVED_DIR
    pending_record = preserved_dir / _cfg.CONFLICT_DELIVERY_PENDING_RECORD
    if not _cfg.exists(pending_record):
        return False
    try:
        _cfg.safe_parent_chain(prefix, preserved_dir)
        info = preserved_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
            return False
        if not _cfg.regular(pending_record):
            return False
        entries = _read_conflict_delivery_entries(
            prefix,
            _cfg.CONFLICT_DELIVERY_PENDING_RECORD,
            "冲突待提示记录",
        )
    except (OSError, _cfg.InstallError, UnicodeError):
        return False
    return bool(entries)
