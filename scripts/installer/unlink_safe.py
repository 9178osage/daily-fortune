"""Verified file unlinking, stream restoration, and unlink-guard cleanup."""
from contextlib import suppress
import errno
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import BinaryIO, Optional
import uuid

from . import config as _cfg
from . import fs_ops as _fs
from . import payloads as _pld
from . import markers as _mrk


def _unlink_preserved_roots(prefix: Path) -> tuple[Path, ...]:
    return (
        prefix / _cfg.BIN_PRESERVED_DIR,
        prefix / _cfg.LAUNCHER.parent / _cfg.BIN_PRESERVED_DIR,
        prefix / _cfg.BASE / _cfg.PRESERVED_DIR,
    )


def _write_unlink_preserved_notice(prefix: Path, target: Path) -> Path:
    notice = target.parent / _cfg.UNLINK_PRESERVED_NOTICE
    if _cfg.exists(notice):
        parsed = _read_unlink_preserved_notice(prefix, notice)
        if parsed != target:
            raise _cfg.InstallError("启动器归档提示记录指向其他文件：{}".format(notice))
        return notice
    info = target.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or _cfg.reparse_point(info)
    ):
        raise _cfg.InstallError("启动器持久归档不是普通文件：{}".format(target))
    _mrk._write_atomic_marker(
        notice,
        {
            "schema": 1,
            "path": str(target),
        },
    )
    return notice


def _read_unlink_preserved_notice(prefix: Path, notice: Path) -> Path:
    if notice.name != _cfg.UNLINK_PRESERVED_NOTICE or not _cfg.regular(notice):
        raise _cfg.InstallError("启动器归档提示记录不是普通文件：{}".format(notice))
    try:
        payload = _cfg.read_json(notice, "启动器归档提示记录")
    except (OSError, _cfg.InstallError, UnicodeError) as error:
        raise _cfg.InstallError("启动器归档提示记录损坏：{}（{}）".format(notice, error)) from error
    if not isinstance(payload, dict) or set(payload) != {"schema", "path"}:
        raise _cfg.InstallError("启动器归档提示记录格式不受支持：{}".format(notice))
    if type(payload.get("schema")) is not int or payload["schema"] != 1:
        raise _cfg.InstallError("启动器归档提示记录版本不受支持：{}".format(notice))
    raw_target = payload.get("path")
    if not isinstance(raw_target, str) or not raw_target:
        raise _cfg.InstallError("启动器归档提示记录字段损坏：{}".format(notice))
    target = Path(raw_target)
    valid_root = False
    for root in _unlink_preserved_roots(prefix):
        try:
            relative = target.relative_to(root)
        except ValueError:
            continue
        if (
            len(relative.parts) == 2
            and _cfg.UNLINK_PRESERVED_UUID_NAME.fullmatch(relative.parts[0]) is not None
            and Path(relative.parts[1]) == Path(_cfg.LAUNCHER.name)
        ):
            valid_root = True
            break
    if (
        not valid_root
        or not target.is_absolute()
        or ".." in target.parts
        or target.parent != notice.parent
    ):
        raise _cfg.InstallError("启动器归档提示记录路径越界：{}".format(notice))
    try:
        _cfg.safe_parent_chain(prefix, target.parent)
        target_info = target.lstat()
    except (OSError, _cfg.InstallError) as error:
        raise _cfg.InstallError("启动器归档提示目标不可读取：{}（{}）".format(target, error)) from error
    if (
        not stat.S_ISREG(target_info.st_mode)
        or stat.S_ISLNK(target_info.st_mode)
        or _cfg.reparse_point(target_info)
    ):
        raise _cfg.InstallError("启动器归档提示目标身份不一致：{}".format(target))
    return target


def _clear_unlink_preserved_notice(prefix: Path, target: Path) -> None:
    notice = target.parent / _cfg.UNLINK_PRESERVED_NOTICE
    if not _cfg.exists(notice):
        return
    if _read_unlink_preserved_notice(prefix, notice) != target:
        raise _cfg.InstallError("启动器归档提示记录不匹配目标：{}".format(notice))
    _unlink_verified_regular_file(notice, target.parent)
    _fs._fsync_dir_required(target.parent)


def _emit_unlink_preserved_notice(target: Path) -> None:
    print(
        "启动器最后文件名保护副本已保留至：{}".format(target),
        file=sys.stderr,
        flush=True,
    )


def _unlink_preserved_archive_paths(prefix: Path) -> list[Path]:
    targets: list[Path] = []
    for archive_root in _unlink_preserved_roots(prefix):
        if not _cfg.exists(archive_root):
            continue
        root_info = archive_root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or stat.S_ISLNK(root_info.st_mode)
            or _cfg.reparse_point(root_info)
        ):
            raise _cfg.InstallError(
                "启动器持久归档目录不是普通目录：{}".format(archive_root)
            )
        _cfg.safe_parent_chain(prefix, archive_root)
        for archive_dir in sorted(archive_root.iterdir()):
            if _cfg.UNLINK_PRESERVED_UUID_NAME.fullmatch(archive_dir.name) is None:
                continue
            info = archive_dir.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or _cfg.reparse_point(info)
            ):
                continue
            _cfg.safe_parent_chain(prefix, archive_dir)
            target = archive_dir / _cfg.LAUNCHER.name
            if _cfg.regular(target):
                targets.append(target)
    return targets


def _is_unlink_guard_name(name: str) -> bool:
    prefix = ".daily-fortune-unlink-guard-"
    if not name.startswith(prefix):
        return False
    encoded = name[len(prefix):]
    if len(encoded) <= 33 or encoded[32] != "-" or not _cfg.HEX32_NAME.fullmatch(encoded[:32]):
        return False
    target_name = encoded[33:]
    return (
        target_name == _cfg.LAUNCHER.name
        or _cfg.STAGED_LAUNCHER_NAME.fullmatch(target_name) is not None
    )


def _bin_unlink_quarantine_inner_name(name: str) -> Optional[str]:
    if not name.startswith("."):
        return None
    embedded = name[1:]
    marker = ".unlink-"
    marker_at = embedded.rfind(marker)
    if marker_at <= 0:
        return None
    inner_name = embedded[:marker_at]
    suffix = embedded[marker_at + len(marker):]
    if not suffix or re.fullmatch(r"[A-Za-z0-9_]{1,32}", suffix) is None:
        return None
    if (
        inner_name == _cfg.LAUNCHER.name
        or _cfg.STAGED_LAUNCHER_NAME.fullmatch(inner_name) is not None
        or _is_unlink_guard_name(inner_name)
    ):
        return inner_name
    return None


def _unlink_quarantine_guard_name(name: str) -> Optional[str]:
    inner_name = _bin_unlink_quarantine_inner_name(name)
    return inner_name if inner_name is not None and _is_unlink_guard_name(inner_name) else None


def _is_unlink_guard_for_target(name: str, target_name: str) -> bool:
    return (
        _is_unlink_guard_name(name)
        and name[len(".daily-fortune-unlink-guard-") + 33:] == target_name
    )


def _unlink_guard_parent_paths(prefix: Path) -> list[Path]:
    candidate_parents = [prefix / _cfg.LAUNCHER.parent]
    base = prefix / _cfg.BASE
    if _cfg.exists(base):
        base_info = base.lstat()
        if (
            not stat.S_ISDIR(base_info.st_mode)
            or stat.S_ISLNK(base_info.st_mode)
            or _cfg.reparse_point(base_info)
        ):
            raise _cfg.InstallError("安装管理目录不是普通目录：{}".format(base))
        for entry in base.iterdir():
            if entry.name not in {_cfg.TRANSACTION, _cfg.STAGING} and not (
                _cfg.CLEANUP_UUID_NAME.fullmatch(entry.name)
                or _cfg.INIT_INSTALL_NAME.fullmatch(entry.name)
                or _cfg.INIT_CHANGE_NAME.fullmatch(entry.name)
            ):
                continue
            candidate_parents.append(entry / _cfg.LAUNCHER.parent)
    for retained_root in {
        prefix / _cfg.BASE / _cfg.PRESERVED_DIR,
        (prefix / _cfg.BASE).parent,
    }:
        if not retained_root.is_relative_to(prefix):
            continue
        if not _cfg.exists(retained_root):
            continue
        root_info = retained_root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or stat.S_ISLNK(root_info.st_mode)
            or _cfg.reparse_point(root_info)
        ):
            continue
        _cfg.safe_parent_chain(prefix, retained_root)
        for retained in retained_root.iterdir():
            if _cfg.PRESERVED_UUID_NAME.fullmatch(retained.name) is None:
                continue
            retained_info = retained.lstat()
            if (
                stat.S_ISDIR(retained_info.st_mode)
                and not stat.S_ISLNK(retained_info.st_mode)
                and not _cfg.reparse_point(retained_info)
            ):
                candidate_parents.append(retained / _cfg.LAUNCHER.parent)
    return candidate_parents


def _walk_unlink_guard_tree(prefix: Path) -> tuple[list[Path], list[Path]]:
    guards: list[Path] = []
    quarantines: list[Path] = []
    for parent in _unlink_guard_parent_paths(prefix):
        if not _cfg.exists(parent):
            continue
        parent_info = parent.lstat()
        if not _cfg._is_plain_dir(parent_info):
            continue
        _cfg.safe_parent_chain(prefix, parent)
        pending_dirs = [parent]
        seen_dirs: set[tuple[int, int]] = set()
        while pending_dirs:
            directory = pending_dirs.pop()
            directory_info = directory.lstat()
            identity = (directory_info.st_dev, directory_info.st_ino)
            if identity in seen_dirs:
                continue
            seen_dirs.add(identity)
            for entry in sorted(directory.iterdir()):
                info = entry.lstat()
                if _is_unlink_guard_name(entry.name) and _cfg._is_plain_reg(info):
                    guards.append(entry)
                    continue
                if _cfg._is_plain_dir(info) and _unlink_quarantine_guard_name(entry.name) is not None:
                    _cfg.safe_parent_chain(prefix, entry)
                    quarantines.append(entry)
                    pending_dirs.append(entry)
    return guards, quarantines


def _unlink_guard_paths(prefix: Path) -> list[Path]:
    return _walk_unlink_guard_tree(prefix)[0]


def _unlink_quarantine_dirs(prefix: Path) -> list[Path]:
    return _walk_unlink_guard_tree(prefix)[1]


def _cleanup_empty_unlink_quarantines(prefix: Path) -> bool:
    all_cleared = True
    for quarantine in sorted(
        _unlink_quarantine_dirs(prefix),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        try:
            quarantine.rmdir()
            _fs._fsync_dir_required(quarantine.parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                continue
            all_cleared = False
            print(
                "空启动器隔离目录暂未清理：{}（{}）".format(quarantine, error),
                file=sys.stderr,
                flush=True,
            )
        except _cfg.InstallError as error:
            all_cleared = False
            print(
                "空启动器隔离目录暂未同步：{}（{}）".format(quarantine, error),
                file=sys.stderr,
                flush=True,
            )
    return all_cleared


def _matching_unlink_guards(
    prefix: Path,
    target: Path,
) -> list[tuple[Path, int, int]]:
    target_info = target.lstat()
    if target_info.st_nlink <= 1:
        return []
    matches: list[tuple[Path, int, int]] = []
    for guard in _unlink_guard_paths(prefix):
        try:
            info = guard.lstat()
        except FileNotFoundError:
            continue
        if info.st_dev == target_info.st_dev and info.st_ino == target_info.st_ino:
            matches.append((guard, info.st_dev, info.st_ino))
    return matches


def _cleanup_matching_unlink_guards(prefix: Path, target: Path) -> bool:
    all_cleared = True
    for guard, expected_dev, expected_ino in _matching_unlink_guards(prefix, target):
        guard_parent = guard.parent
        try:
            info = guard.lstat()
            target_info = target.lstat()
            if (
                not _cfg._is_plain_reg(info)
                or not _cfg._is_plain_reg(target_info)
                or info.st_nlink < 2
                or target_info.st_nlink < 2
                or (info.st_dev, info.st_ino) != (expected_dev, expected_ino)
                or (target_info.st_dev, target_info.st_ino)
                != (expected_dev, expected_ino)
            ):
                raise _cfg.InstallError("保护名路径已被替换")
            raw = guard.read_bytes()
            rel_path = guard.relative_to(prefix)
            item = _cfg._VerifiedFile.from_stat(
                rel_path,
                info,
                expected_hash=_cfg.digest(raw),
            )
            issue = _unlink_verified_file_unprotected(prefix, item)
        except (OSError, _cfg.InstallError, UnicodeError) as error:
            issue = str(error)
        if issue is not None:
            all_cleared = False
            print(
                "启动器持久归档已保留，但冗余保护名未清理：{}（{}）".format(
                    guard,
                    issue,
                ),
                file=sys.stderr,
                flush=True,
            )
            continue
        current = guard_parent
        while (
            current != prefix
            and _unlink_quarantine_guard_name(current.name) is not None
        ):
            try:
                current.rmdir()
                _fs._fsync_dir_required(current.parent)
            except FileNotFoundError:
                pass
            except OSError:
                break
            current = current.parent
    return all_cleared


def _recover_unlink_preserved_notices(prefix: Path) -> None:
    if sys.platform == "win32" or not _cfg.exists(prefix):
        return
    handled: set[Path] = set()
    ready_to_clear: list[tuple[Path, bool]] = []
    for target in _unlink_preserved_archive_paths(prefix):
        notice = target.parent / _cfg.UNLINK_PRESERVED_NOTICE
        if not _cfg.exists(notice):
            continue
        parsed = _read_unlink_preserved_notice(prefix, notice)
        _emit_unlink_preserved_notice(parsed)
        handled.add(parsed)
        ready_to_clear.append(
            (parsed, _cleanup_matching_unlink_guards(prefix, parsed))
        )

    for target in _unlink_preserved_archive_paths(prefix):
        if target in handled or _cfg.exists(target.parent / _cfg.UNLINK_PRESERVED_NOTICE):
            continue
        if not _matching_unlink_guards(prefix, target):
            continue
        _write_unlink_preserved_notice(prefix, target)
        _emit_unlink_preserved_notice(target)
        ready_to_clear.append(
            (target, _cleanup_matching_unlink_guards(prefix, target))
        )
    empty_quarantines_cleared = _cleanup_empty_unlink_quarantines(prefix)
    for target, matching_guards_cleared in ready_to_clear:
        if matching_guards_cleared and empty_quarantines_cleared:
            _clear_unlink_preserved_notice(prefix, target)


def _preserve_launcher_last_name(prefix: Path, source: Path) -> Path:
    if sys.platform == "win32":
        raise _cfg.InstallError("Windows 不使用同卷最后文件名保护。")
    bin_root = prefix / _cfg.LAUNCHER.parent
    base_root = prefix / _cfg.BASE
    try:
        source_info = source.lstat()
    except OSError as error:
        raise _cfg.InstallError("无法读取启动器最后文件名保护源：{}".format(source)) from error
    if (
        not stat.S_ISREG(source_info.st_mode)
        or stat.S_ISLNK(source_info.st_mode)
        or _cfg.reparse_point(source_info)
    ):
        raise _cfg.InstallError("启动器最后文件名保护源不是普通文件：{}".format(source))
    candidates: list[tuple[Path, Path]] = [(prefix, prefix / _cfg.BIN_PRESERVED_DIR)]
    if source.is_relative_to(bin_root):
        candidates.append((bin_root, bin_root / _cfg.BIN_PRESERVED_DIR))
    elif source.is_relative_to(base_root):
        candidates.append((base_root, base_root / _cfg.PRESERVED_DIR))
    else:
        raise _cfg.InstallError("启动器保护名不在受管同卷目录内：{}".format(source))
    trusted_parent: Optional[Path] = None
    archive_root: Optional[Path] = None
    for candidate_parent, candidate_root in candidates:
        with suppress(OSError):
            parent_info = candidate_parent.lstat()
            if (
                stat.S_ISDIR(parent_info.st_mode)
                and not _cfg.reparse_point(parent_info)
                and parent_info.st_dev == source_info.st_dev
                and os.access(candidate_parent, os.W_OK | os.X_OK)
            ):
                trusted_parent = candidate_parent
                archive_root = candidate_root
                break
    if trusted_parent is None or archive_root is None:
        raise _cfg.InstallError("找不到启动器保护名的同卷保留目录：{}".format(source))
    _cfg.safe_parent_chain(prefix, trusted_parent)
    if _cfg.exists(archive_root):
        archive_info = archive_root.lstat()
        if (
            not stat.S_ISDIR(archive_info.st_mode)
            or stat.S_ISLNK(archive_info.st_mode)
            or _cfg.reparse_point(archive_info)
        ):
            raise _cfg.InstallError("启动器保留目录不是普通目录或为符号链接：{}".format(archive_root))
    else:
        archive_root.mkdir(mode=0o700)
    archive_dir = archive_root / f"{_cfg.UNLINK_PRESERVED_PREFIX}{uuid.uuid4().hex}"
    archive_dir.mkdir(mode=0o700)
    target = archive_dir / _cfg.LAUNCHER.name
    try:
        os.link(source, target)
        linked_info = target.lstat()
        if (
            linked_info.st_dev != source_info.st_dev
            or linked_info.st_ino != source_info.st_ino
        ):
            raise _cfg.InstallError("启动器最后文件名保护副本身份不一致：{}".format(target))
        _fs._fsync_archive_move(target.parent, archive_root, source.parent)
        _write_unlink_preserved_notice(prefix, target)
        _emit_unlink_preserved_notice(target)
        return target
    except BaseException:
        with suppress(OSError):
            if not any(archive_dir.iterdir()):
                archive_dir.rmdir()
        raise


def _recover_quarantined_bin_target(prefix: Path, target: Path) -> Optional[str]:
    if sys.platform == "win32" or not _cfg.exists(target.parent):
        return None
    try:
        _cfg.safe_parent_chain(prefix, target.parent)
        parent_info = target.parent.lstat()
    except (OSError, _cfg.InstallError) as error:
        return str(error)
    if (
        not stat.S_ISDIR(parent_info.st_mode)
        or stat.S_ISLNK(parent_info.st_mode)
        or _cfg.reparse_point(parent_info)
    ):
        return str(target.parent)
    for entry in sorted(target.parent.iterdir()):
        if _bin_unlink_quarantine_inner_name(entry.name) != target.name:
            continue
        try:
            entry_info = entry.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            return str(error)
        if (
            not stat.S_ISDIR(entry_info.st_mode)
            or stat.S_ISLNK(entry_info.st_mode)
            or _cfg.reparse_point(entry_info)
        ):
            continue
        _cfg.safe_parent_chain(prefix, entry)
        quarantined = entry / target.name
        if _cfg.exists(quarantined) and not _cfg.exists(target):
            try:
                qinfo = quarantined.lstat()
                if (
                    stat.S_ISREG(qinfo.st_mode)
                    and not stat.S_ISLNK(qinfo.st_mode)
                    and not _cfg.reparse_point(qinfo)
                ):
                    _fs.rename_exclusive(quarantined, target)
                    _fs._fsync_dir_required(target.parent)
                    _fs._fsync_dir_required(entry)
            except FileExistsError:
                pass
            except (OSError, _cfg.InstallError) as error:
                return str(error)
        try:
            entry.rmdir()
            _fs._fsync_dir_required(target.parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                continue
            return str(error)
        except _cfg.InstallError as error:
            return str(error)
    return None


def _hash_verified_regular_file(path: Path, expected_info: os.stat_result) -> Optional[str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags)
    with os.fdopen(fd, "rb") as stream:
        fd_info = os.fstat(stream.fileno())
        if not _cfg._is_plain_reg(fd_info) or _stat_identity(fd_info) != _stat_identity(expected_info):
            return None
        total, digest_hex = _stream_sha256(stream)
        fd_after = os.fstat(stream.fileno())
        if total != fd_info.st_size or _stat_identity(fd_after) != _stat_identity(expected_info):
            return None
        return digest_hex


def _verify_preserved_guard_for_unlink(
    prefix: Path,
    guard: Path,
    preserved: Path,
    expected_identity: tuple[int, int],
) -> tuple[Optional[os.stat_result], Optional[str]]:
    try:
        preserved_info = preserved.lstat()
    except OSError as error:
        return None, str(error)
    if not _cfg._is_plain_reg(preserved_info) or (preserved_info.st_dev, preserved_info.st_ino) != expected_identity:
        return None, "保护名路径已被替换"
    try:
        guard_info = guard.lstat()
    except FileNotFoundError:
        if preserved_info.st_nlink == 1:
            _clear_unlink_preserved_notice(prefix, preserved)
        return None, None
    except OSError as error:
        return None, str(error)
    if (
        not _cfg._is_plain_reg(guard_info)
        or (guard_info.st_dev, guard_info.st_ino) != expected_identity
        or preserved_info.st_nlink < 2
        or guard_info.st_nlink < 2
    ):
        return None, "保护名路径已被替换"
    try:
        rechecked = preserved.lstat()
    except OSError as error:
        return None, str(error)
    if (
        not _cfg._is_plain_reg(rechecked)
        or (rechecked.st_dev, rechecked.st_ino) != expected_identity
        or rechecked.st_nlink < 2
    ):
        return None, "保护名路径已被替换"
    return guard_info, None


def _cleanup_bin_guard_file(
    prefix: Path,
    guard: Path,
    candidate_hashes: Optional[list[str]],
    *,
    keep_last_name: bool,
) -> Optional[str]:
    if sys.platform != "win32":
        guard_parent = guard.parent
        preserved: Optional[Path] = None
        try:
            _cfg.safe_parent_chain(prefix, guard_parent)
            info = guard.lstat()
        except FileNotFoundError:
            return None
        except (OSError, _cfg.InstallError) as error:
            return str(error)
        if not _cfg._is_plain_reg(info):
            return str(guard)
        expected_identity = (info.st_dev, info.st_ino)
        try:
            actual_hash = _hash_verified_regular_file(guard, info)
        except FileNotFoundError:
            return None
        except OSError as error:
            return str(error)
        if actual_hash is None:
            return "保护名路径已被替换"
        if (
            info.st_nlink == 1
            and (
                keep_last_name
                or candidate_hashes is None
                or actual_hash not in candidate_hashes
            )
        ):
            try:
                preserved = _preserve_launcher_last_name(prefix, guard)
            except FileNotFoundError:
                return None
            except (OSError, _cfg.InstallError) as error:
                return str(error)
            verified_info, verify_issue = _verify_preserved_guard_for_unlink(
                prefix, guard, preserved, expected_identity,
            )
            if verify_issue is not None:
                return verify_issue
            if verified_info is None:
                return None
            try:
                verified_hash = _hash_verified_regular_file(guard, verified_info)
            except FileNotFoundError:
                with suppress(OSError, _cfg.InstallError):
                    if preserved.lstat().st_nlink == 1:
                        _clear_unlink_preserved_notice(prefix, preserved)
                return None
            except OSError as error:
                return str(error)
            if verified_hash is None:
                return "保护名路径已被替换"
            info = verified_info
            actual_hash = verified_hash
        try:
            rel_path = guard.relative_to(prefix)
        except ValueError:
            return str(guard)
        item = _cfg._VerifiedFile.from_stat(
            rel_path,
            info,
            expected_hash=actual_hash,
        )
        issue = _unlink_verified_file_unprotected(prefix, item)
        if issue is not None:
            return issue
        _fs._fsync_dir_required(guard_parent)
        if preserved is not None:
            _clear_unlink_preserved_notice(prefix, preserved)
    return None


def _collect_bin_unlink_artifacts(
    prefix: Path,
    root: Path,
    *,
    target_name: Optional[str] = None,
) -> tuple[list[Path], list[Path]]:
    guard_files: list[Path] = []
    quarantine_dirs: list[Path] = []
    pending_dirs = [root]
    seen_dirs: set[tuple[int, int]] = set()
    while pending_dirs:
        directory = pending_dirs.pop()
        try:
            dir_info = directory.lstat()
        except FileNotFoundError:
            continue
        identity = (dir_info.st_dev, dir_info.st_ino)
        if identity in seen_dirs:
            continue
        seen_dirs.add(identity)
        for entry in sorted(directory.iterdir()):
            try:
                info = entry.lstat()
            except FileNotFoundError:
                continue
            is_dir = (
                stat.S_ISDIR(info.st_mode)
                and not stat.S_ISLNK(info.st_mode)
                and not _cfg.reparse_point(info)
            )
            if is_dir:
                inner_name = _bin_unlink_quarantine_inner_name(entry.name)
                if inner_name is not None and (
                    target_name is None
                    or inner_name == target_name
                    or _is_unlink_guard_for_target(inner_name, target_name)
                ):
                    _cfg.safe_parent_chain(prefix, entry)
                    quarantine_dirs.append(entry)
                    pending_dirs.append(entry)
                continue
            if (
                stat.S_ISREG(info.st_mode)
                and not stat.S_ISLNK(info.st_mode)
                and not _cfg.reparse_point(info)
            ):
                matches_guard = (
                    _is_unlink_guard_name(entry.name)
                    if target_name is None
                    else _is_unlink_guard_for_target(entry.name, target_name)
                )
                if matches_guard or (
                    directory != root
                    and entry.name == _bin_unlink_quarantine_inner_name(directory.name)
                ):
                    guard_files.append(entry)
    return guard_files, quarantine_dirs


def _cleanup_target_bin_guards(
    prefix: Path,
    target: Path,
    candidate_hashes: Optional[list[str]],
    *,
    keep_last_name: bool,
) -> Optional[str]:
    if sys.platform == "win32" or not _cfg.exists(target.parent):
        return None
    parent = target.parent
    try:
        _cfg.safe_parent_chain(prefix, parent)
        parent_info = parent.lstat()
    except (OSError, _cfg.InstallError) as error:
        return str(error)
    if (
        not stat.S_ISDIR(parent_info.st_mode)
        or stat.S_ISLNK(parent_info.st_mode)
        or _cfg.reparse_point(parent_info)
    ):
        return str(parent)

    guard_files, quarantine_dirs = _collect_bin_unlink_artifacts(
        prefix, parent, target_name=target.name,
    )
    issues: list[str] = []
    for guard in guard_files:
        issue = _cleanup_bin_guard_file(
            prefix,
            guard,
            candidate_hashes,
            keep_last_name=keep_last_name,
        )
        if issue is not None:
            issues.append(issue)
    for quarantine in sorted(quarantine_dirs, key=lambda path: len(path.parts), reverse=True):
        try:
            quarantine.rmdir()
            _fs._fsync_dir_required(quarantine.parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                issues.append(str(error))
        except _cfg.InstallError as error:
            issues.append(str(error))
    return "、".join(issues) if issues else None


def _has_valid_receipt(prefix: Path) -> bool:
    receipt = prefix / _cfg.RECEIPT
    if not _cfg.exists(receipt):
        return False
    try:
        _cfg.safe_parent_chain(prefix, receipt.parent)
        if not _cfg.regular(receipt):
            return False
        _pld.read_receipt(receipt)
        return True
    except (OSError, _cfg.InstallError, UnicodeError):
        return False


def _has_managed_bin_cleanup_authority(prefix: Path) -> bool:
    if _has_valid_receipt(prefix):
        return True
    try:
        if _mrk._has_pending_install_marker(prefix):
            return True
    except (OSError, _cfg.InstallError):
        return False
    base = prefix / _cfg.BASE
    if not _cfg.exists(base):
        return False
    try:
        _cfg.safe_parent_chain(prefix, base)
        return _mrk._is_valid_committed_marker(base / _cfg.COMMITTED_MARKER)
    except (OSError, _cfg.InstallError):
        return False


def _cleanup_orphan_bin_unlink_artifacts(
    prefix: Path,
    *,
    allow_mutation: Optional[bool] = None,
) -> None:
    if sys.platform == "win32" or not _cfg.exists(prefix):
        return
    if allow_mutation is None:
        allow_mutation = _has_managed_bin_cleanup_authority(prefix)
    bin_dir = prefix / _cfg.LAUNCHER.parent
    if not _cfg.exists(bin_dir):
        return
    if not allow_mutation:
        orphan_files: list[Path] = []
        quarantine_dirs: list[Path] = []
        try:
            bin_info = bin_dir.lstat()
            if not _cfg._is_plain_dir(bin_info):
                return
            _cfg.safe_parent_chain(prefix, bin_dir)
            orphan_files, quarantine_dirs = _collect_bin_unlink_artifacts(prefix, bin_dir)
        except (OSError, _cfg.InstallError):
            return
        suspects = list(orphan_files)
        for quarantine in quarantine_dirs:
            if not any(orphan.is_relative_to(quarantine) for orphan in orphan_files):
                suspects.append(quarantine)
        if suspects:
            print(
                "未确认受管安装或恢复记录，已原地保留疑似启动器保护残留：{}".format(
                    "、".join(str(path) for path in suspects)
                ),
                file=sys.stderr,
                flush=True,
            )
        return
    bin_info = bin_dir.lstat()
    if not _cfg._is_plain_dir(bin_info):
        raise _cfg.InstallError("安装命令目录不是普通目录：{}".format(bin_dir))
    _cfg.safe_parent_chain(prefix, bin_dir)

    orphan_files, quarantine_dirs = _collect_bin_unlink_artifacts(prefix, bin_dir)
    for orphan in orphan_files:
        issue = _cleanup_bin_guard_file(
            prefix,
            orphan,
            None,
            keep_last_name=True,
        )
        if issue is not None:
            print(
                "遗留启动器保护文件未能清理（{}）：{}".format(issue, orphan),
                file=sys.stderr,
                flush=True,
            )

    for quarantine in sorted(quarantine_dirs, key=lambda path: len(path.parts), reverse=True):
        try:
            quarantine.rmdir()
            _fs._fsync_dir_required(quarantine.parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                continue
            print(
                "空启动器隔离目录暂未清理：{}（{}）".format(quarantine, error),
                file=sys.stderr,
                flush=True,
            )
        except _cfg.InstallError as error:
            print(
                "空启动器隔离目录暂未同步：{}（{}）".format(quarantine, error),
                file=sys.stderr,
                flush=True,
            )


def _preserved_source_allowed_roots(prefix: Path) -> tuple[Path, ...]:
    roots: list[Path] = []
    fallback_dir = prefix / _cfg.BASE / _cfg.PRESERVED_DIR
    roots.append(fallback_dir)
    with suppress(OSError):
        backup_root = _fs.backup_directory(prefix)
        if backup_root not in roots:
            roots.append(backup_root)
    return tuple(roots)


def _unlink_verified_regular_file(path: Path, root: Path) -> None:
    if not _cfg.regular(path):
        raise _cfg.InstallError("记录文件不是普通文件或为符号链接，已停止：{}".format(path))
    info = path.lstat()
    raw = path.read_bytes()
    rel_path = path.relative_to(root)
    item = _cfg._VerifiedFile.from_stat(
        rel_path,
        info,
        expected_hash=_cfg.digest(raw),
    )
    issue = _unlink_verified_file(root, item, verify_identity=True)
    if issue is not None:
        raise _cfg.InstallError("记录文件校验失败或无法清理：{}".format(path))
    _fs._fsync_dir_required(path.parent)


def _stream_sha256(stream) -> tuple[int, str]:
    hasher = hashlib.sha256()
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        hasher.update(chunk)
    return total, hasher.hexdigest()


def _matches_expected_bytes(
    data: bytes,
    *,
    expected_kind: str,
    expected_hash: Optional[str] = None,
    expected_receipt: Optional[dict[str, str]] = None,
    expected_journal: Optional[dict[str, object]] = None,
) -> bool:
    try:
        if expected_kind == "journal":
            return _cfg._load_json_bytes(data, "安装恢复记录") == expected_journal
        if expected_kind == "receipt":
            return _pld._checked_receipt_object(_cfg._load_json_bytes(data, "安装清单")) == expected_receipt
        return expected_hash is not None and _cfg.digest(data) == expected_hash
    except (_cfg.InstallError, UnicodeError):
        return False


def _stat_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _restore_unlinked_stream(stream: BinaryIO, target: Path, info: os.stat_result) -> Path:
    final_mode = stat.S_IMODE(info.st_mode) if sys.platform != "win32" else 0o600
    initial_mode = (final_mode | 0o200) if sys.platform != "win32" else 0o600
    tmp = target.with_name(f".{target.name}.restore-{uuid.uuid4().hex}")
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = os.open(str(tmp), flags, initial_mode)
    published: Optional[Path] = None
    try:
        try:
            out_stream_cm = os.fdopen(fd, "w+b")
        except BaseException:
            os.close(fd)
            raise
        stream.seek(0)
        with out_stream_cm as out_stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                out_stream.write(chunk)
            out_stream.flush()
            if sys.platform != "win32":
                out_fd = out_stream.fileno()
                os.fchmod(out_fd, initial_mode)
                _fs._copy_fd_posix_xattrs(stream.fileno(), out_fd, target, tmp)
                if sys.platform == "darwin":
                    _fs._copy_fd_darwin_acl(stream.fileno(), out_fd, target, tmp)
                os.fchmod(out_fd, final_mode)
                if stat.S_IMODE(os.fstat(out_fd).st_mode) != final_mode:
                    raise _cfg.InstallError("无法恢复目标文件权限：{}".format(tmp))
            os.fsync(out_stream.fileno())
        try:
            _fs.rename_exclusive(tmp, target)
            published = target
        except FileExistsError:
            dest = target.with_name(f"{target.name}.recovered-{uuid.uuid4().hex}")
            _fs.rename_exclusive(tmp, dest)
            published = dest
        _fs._fsync_dir_required(published.parent)
        return published
    except BaseException as error:
        if published is None and _cfg.exists(tmp) and isinstance(
            error,
            (OSError, _cfg.InstallError, UnicodeError),
        ):
            raise _cfg.InstallError(
                "恢复数据写入或同步失败，临时副本已保留至 {}：{}".format(tmp, error)
            ) from error
        raise


def _unlink_verified_file_unprotected(
    root: Path,
    item: _cfg._VerifiedFile,
    *,
    verify_identity: bool = True,
) -> Optional[str]:
    path = root / item.rel_path

    def rejected(reason: str) -> str:
        if sys.platform == "win32":
            return f"{item.rel}（{reason}）"
        return item.rel

    def opened_matches_path(open_info: os.stat_result, path_info: os.stat_result) -> bool:
        if sys.platform == "win32":
            return open_info.st_size == path_info.st_size
        return _stat_identity(open_info) == _stat_identity(path_info)

    def matches_stream(stream: BinaryIO, fd_info: os.stat_result) -> bool:
        if item.expected_kind in {"journal", "receipt"}:
            if fd_info.st_size > 1024 * 1024:
                return False
            data = stream.read()
            return _matches_expected_bytes(
                data,
                expected_kind=item.expected_kind,
                expected_receipt=item.expected_receipt,
                expected_journal=item.expected_journal,
            )
        total, actual_hash = _stream_sha256(stream)
        return (
            total == fd_info.st_size
            and item.expected_hash is not None
            and actual_hash == item.expected_hash
        )

    try:
        pre_info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        return f"{item.rel}（{error}）"
    if (
        not stat.S_ISREG(pre_info.st_mode)
        or stat.S_ISLNK(pre_info.st_mode)
        or _cfg.reparse_point(pre_info)
    ):
        return rejected("路径不是普通文件")
    expected_identity = (item.dev, item.ino, item.size, item.mtime_ns, item.ctime_ns)
    if verify_identity and _stat_identity(pre_info) != expected_identity:
        return rejected("路径在登记后发生身份变化")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        return f"{item.rel}（{error}）"
    try:
        with os.fdopen(fd, "rb") as stream:
            fd_pre = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(fd_pre.st_mode)
                or _cfg.reparse_point(fd_pre)
                or not opened_matches_path(fd_pre, pre_info)
            ):
                return rejected("打开对象与校验对象不一致")
            if not matches_stream(stream, fd_pre):
                return rejected("文件内容与登记值不一致")
            fd_mid = os.fstat(stream.fileno())
            if _stat_identity(fd_mid) != _stat_identity(fd_pre):
                return rejected("读取时文件身份发生变化")
            try:
                post_info = path.lstat()
            except FileNotFoundError:
                return None
            except OSError as error:
                return f"{item.rel}（{error}）"
            if _stat_identity(post_info) != _stat_identity(pre_info):
                return rejected("删除前路径发生变化")
            # On filesystems with 1-second timestamp granularity (e.g. HFS+), re-verify digest before unlink.
            if (
                fd_mid.st_mtime_ns % 1_000_000_000 == 0
                and fd_mid.st_ctime_ns % 1_000_000_000 == 0
            ):
                stream.seek(0)
                if not matches_stream(stream, fd_pre):
                    return rejected("低精度时间戳二次校验失败")
                if _stat_identity(os.fstat(stream.fileno())) != _stat_identity(fd_pre):
                    return rejected("低精度二次校验时身份变化")
            if sys.platform != "win32":
                quarantine_dir = Path(
                    tempfile.mkdtemp(
                        prefix=f".{path.name}.unlink-",
                        dir=str(path.parent),
                    )
                )
                os.chmod(quarantine_dir, 0o700)
                quarantine = quarantine_dir / path.name

                def remove_empty_quarantine_dir() -> None:
                    with suppress(OSError):
                        if _cfg.exists(quarantine_dir) and not any(quarantine_dir.iterdir()):
                            quarantine_dir.rmdir()
                            _fs._fsync_dir_required(path.parent)

                try:
                    _fs.rename_exclusive(path, quarantine)
                except FileNotFoundError:
                    remove_empty_quarantine_dir()
                    return None
                except OSError as error:
                    remove_empty_quarantine_dir()
                    return f"{item.rel}（{error}）"
                try:
                    _fs._fsync_dir_required(path.parent)
                    _fs._fsync_dir_required(quarantine_dir)
                    _fs._fsync_dir_required(quarantine_dir.parent)
                except (OSError, _cfg.InstallError) as sync_error:
                    if _cfg.exists(quarantine) and not _cfg.exists(path):
                        try:
                            _fs.rename_exclusive(quarantine, path)
                            with suppress(OSError, _cfg.InstallError):
                                _fs._fsync_dir_required(path.parent)
                            remove_empty_quarantine_dir()
                        except OSError:
                            pass
                    return f"{item.rel}（隔离后目录同步失败：{sync_error}）"
                try:
                    quarantined_info = quarantine.lstat()
                except FileNotFoundError:
                    return item.rel
                except OSError as error:
                    return f"{item.rel}（{error}）"
                if (
                    not stat.S_ISREG(quarantined_info.st_mode)
                    or stat.S_ISLNK(quarantined_info.st_mode)
                    or _cfg.reparse_point(quarantined_info)
                    or (
                        quarantined_info.st_dev,
                        quarantined_info.st_ino,
                        quarantined_info.st_size,
                    ) != (
                        fd_pre.st_dev,
                        fd_pre.st_ino,
                        fd_pre.st_size,
                    )
                ):
                    if not _cfg.exists(path):
                        try:
                            _fs.rename_exclusive(quarantine, path)
                            _fs._fsync_dir_required(path.parent)
                            remove_empty_quarantine_dir()
                        except OSError as error:
                            return f"{item.rel}（{quarantine}，{error}）"
                    return item.rel
                if _cfg.exists(path):
                    return item.rel
                try:
                    quarantine.unlink()
                except FileNotFoundError:
                    return item.rel
                except OSError as error:
                    if not _cfg.exists(path):
                        try:
                            _fs.rename_exclusive(quarantine, path)
                            _fs._fsync_dir_required(path.parent)
                            remove_empty_quarantine_dir()
                        except OSError:
                            pass
                    return f"{item.rel}（{error}）"
                try:
                    _fs._fsync_dir_required(path.parent)
                    _fs._fsync_dir_required(quarantine_dir)
                except (OSError, _cfg.InstallError) as sync_error:
                    fd_after = os.fstat(stream.fileno())
                    stream.seek(0)
                    try:
                        recovered = _restore_unlinked_stream(
                            stream,
                            path,
                            fd_after,
                        )
                    except (OSError, _cfg.InstallError, UnicodeError) as recovery_error:
                        return f"{item.rel}（目录同步失败，恢复副本保留：{recovery_error}）"
                    remove_empty_quarantine_dir()
                    return f"{item.rel}（目录同步失败，已恢复至 {recovered}：{sync_error}）"
                remove_empty_quarantine_dir()
                fd_after = os.fstat(stream.fileno())
                stream.seek(0)
                after_ok = matches_stream(stream, fd_after)
                if (
                    not after_ok
                    or fd_after.st_size != fd_pre.st_size
                    or fd_after.st_mtime_ns != fd_pre.st_mtime_ns
                ):
                    try:
                        _restore_unlinked_stream(stream, path, fd_after)
                    except (OSError, _cfg.InstallError, UnicodeError) as error:
                        return f"{item.rel}（{error}）"
                    return item.rel
                return None
    except (OSError, _cfg.InstallError, UnicodeError) as error:
        return f"{item.rel}（{error}）"
    try:
        win_post = path.lstat()
        if _stat_identity(win_post) != _stat_identity(pre_info):
            return rejected("关闭文件后路径发生变化")
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError as error:
        return f"{item.rel}（{error}）"
    return None


def _unlink_verified_file(
    root: Path,
    item: _cfg._VerifiedFile,
    *,
    verify_identity: bool = True,
    prefix: Optional[Path] = None,
) -> Optional[str]:
    path = root / item.rel_path
    guard: Optional[Path] = None
    preserved_guard: Optional[Path] = None
    active_item = item
    guardable = (
        sys.platform != "win32"
        and prefix is not None
        and (
            item.rel_path == _cfg.LAUNCHER
            or path == prefix / _cfg.LAUNCHER
            or (
                path.parent == prefix / _cfg.LAUNCHER.parent
                and _cfg.STAGED_LAUNCHER_NAME.fullmatch(path.name) is not None
            )
        )
        and item.expected_kind == "file"
    )
    if guardable and _cfg.exists(path):
        path_info = path.lstat()
        for old_guard in path.parent.glob(
            f".daily-fortune-unlink-guard-*-{path.name}"
        ):
            try:
                guard_info = old_guard.lstat()
            except OSError:
                continue
            if (
                guard_info.st_dev != path_info.st_dev
                or guard_info.st_ino != path_info.st_ino
            ):
                continue
            raw = old_guard.read_bytes()
            old_item = _cfg._VerifiedFile.from_stat(
                old_guard.relative_to(root),
                guard_info,
                expected_hash=_cfg.digest(raw),
            )
            with suppress(OSError, _cfg.InstallError):
                _unlink_verified_file_unprotected(root, old_item)
    if (
        guardable
    ):
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        except OSError as error:
            return f"{item.rel}（{error}）"
        else:
            if not _cfg._is_plain_reg(info):
                return item.rel
            guard = path.with_name(f".daily-fortune-unlink-guard-{uuid.uuid4().hex}-{path.name}")
            try:
                os.link(path, guard)
                _fs._fsync_dir_required(guard.parent)
            except OSError as error:
                return f"{item.rel}（无法建立同卷保护名：{error}）"
            protected_info = path.lstat()
            active_item = _cfg._VerifiedFile.from_stat(
                item.rel_path,
                protected_info,
                rel=item.rel,
                expected_kind=item.expected_kind,
                expected_hash=item.expected_hash,
                expected_journal=item.expected_journal,
                expected_receipt=item.expected_receipt,
            )

    issue = _unlink_verified_file_unprotected(
        root,
        active_item,
        verify_identity=verify_identity,
    )
    if issue is not None and guard is not None and _cfg.exists(path) and _cfg.exists(guard):
        path_info = path.lstat()
        guard_info = guard.lstat()
        if (
            path_info.st_dev == guard_info.st_dev
            and path_info.st_ino == guard_info.st_ino
        ):
            raw = guard.read_bytes()
            restored_guard_item = _cfg._VerifiedFile.from_stat(
                guard.relative_to(root),
                guard_info,
                expected_hash=_cfg.digest(raw),
            )
            with suppress(OSError, _cfg.InstallError):
                _unlink_verified_file_unprotected(
                    root,
                    restored_guard_item,
                )
    if issue is None and guard is not None and _cfg.exists(guard):
        try:
            guard_info = guard.lstat()
        except FileNotFoundError:
            return issue
        expected_identity = (active_item.dev, active_item.ino)
        if (
            not _cfg._is_plain_reg(guard_info)
            or (guard_info.st_dev, guard_info.st_ino) != expected_identity
        ):
            return f"{item.rel}（保护名路径已被替换）"
        expected_hash = active_item.expected_hash
        if expected_hash is None:
            return f"{item.rel}（缺少启动器保护校验值）"
        if guard_info.st_nlink == 1:
            if prefix is None:
                return f"{item.rel}（缺少启动器保护根目录）"
            try:
                preserved_guard = _preserve_launcher_last_name(prefix, guard)
            except FileNotFoundError:
                return issue
            except (OSError, _cfg.InstallError) as error:
                return f"{item.rel}（无法持久保留最后一个启动器保护名：{error}）"
            verified_info, verify_issue = _verify_preserved_guard_for_unlink(
                prefix, guard, preserved_guard, expected_identity,
            )
            if verify_issue is not None:
                return f"{item.rel}（{verify_issue}）"
            if verified_info is None:
                return issue
            guard_info = verified_info
        cleanup_guard_item = _cfg._VerifiedFile.from_stat(
            guard.relative_to(root),
            guard_info,
            expected_hash=expected_hash,
        )
        guard_issue = _unlink_verified_file_unprotected(root, cleanup_guard_item)
        if guard_issue is not None:
            return guard_issue
        _fs._fsync_dir_required(guard.parent)
        if preserved_guard is not None:
            assert prefix is not None
            _clear_unlink_preserved_notice(prefix, preserved_guard)
    return issue


def _unlink_verified_replaced_source(
    source: Path,
    expected_hash: str,
    root_label_path: Path,
    *,
    prefix: Optional[Path] = None,
) -> None:
    try:
        info = source.lstat()
    except FileNotFoundError:
        return
    if not _cfg._is_plain_reg(info):
        raise _cfg.InstallError("恢复暂存文件不是普通文件或为符号链接，已停止：{}".format(source))
    rel_path = source.relative_to(root_label_path)
    item = _cfg._VerifiedFile.from_stat(
        rel_path,
        info,
        expected_hash=expected_hash,
    )
    issue = _unlink_verified_file(
        root_label_path,
        item,
        verify_identity=True,
        prefix=prefix,
    )
    if issue is not None:
        raise _cfg.InstallError("恢复清理源文件失败：{}".format(source))
