"""Transaction recovery, rollback swaps, and concurrent modification handling."""
from contextlib import suppress
import errno
import os
from pathlib import Path
import stat
import sys
from typing import Optional
import uuid

from . import config as _cfg
from . import fs_ops as _fs
from . import payloads as _pld
from . import markers as _mrk
from . import unlink_safe as _ulk
from . import conflicts as _cnf
from . import cleanup as _cln


def _writable_evacuation_root(pending: Path, slots: list[Path]) -> Path:
    new_root = pending / "new"
    if not _cfg.exists(new_root):
        new_root.mkdir(mode=0o700)
        return new_root
    info = new_root.lstat()
    if not stat.S_ISDIR(info.st_mode) or _cfg.reparse_point(info):
        raise _cfg.InstallError("暂存目录不是普通目录或为符号链接，已停止：{}".format(new_root))

    def new_root_usable() -> bool:
        if not os.access(new_root, os.R_OK | os.W_OK | os.X_OK):
            return False
        checked_parents: set[Path] = set()
        for slot in slots:
            parent = (new_root / slot).parent
            while parent != new_root:
                if parent in checked_parents:
                    parent = parent.parent
                    continue
                checked_parents.add(parent)
                try:
                    if not _cfg.exists(parent):
                        parent = parent.parent
                        continue
                    parent_info = parent.lstat()
                except PermissionError:
                    return False
                if not stat.S_ISDIR(parent_info.st_mode) or _cfg.reparse_point(parent_info):
                    raise _cfg.InstallError("暂存目录不是普通目录或为符号链接，已停止：{}".format(parent))
                if not os.access(parent, os.R_OK | os.W_OK | os.X_OK):
                    return False
                parent = parent.parent
        return True

    if new_root_usable():
        return new_root
    # Do not rename an unreadable directory (POSIX directory rename can require +w on it);
    # keep it untouched inside pending and evacuate live slots into a fresh preserved directory.
    evacuated = pending / f".preserved-unreadable-new-{uuid.uuid4().hex}"
    evacuated.mkdir(mode=0o700)
    return evacuated


_RecoveryOp = tuple[str, Path, Path]


def _slot_matches_expected(path: Path, slot: Path, files: dict[str, str]) -> bool:
    try:
        if slot == Path(_cfg.APP.name):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or _cfg.reparse_point(info):
                return False
            rid = _pld._release_id_for_files(files)
            if rid is not None and _pld._has_flat_package(files):
                _cfg.safe_parent_chain(path.parent, path / "daily_fortune")
            package = (
                path / "daily_fortune"
                if rid is None
                else path / "releases" / rid / "daily_fortune"
            )
            _cfg.safe_parent_chain(path.parent, package)
            pkg_info = package.lstat()
            if not stat.S_ISDIR(pkg_info.st_mode) or _cfg.reparse_point(pkg_info):
                return False
            expected = {
                Path(relative).relative_to(_cfg.APP).as_posix(): value
                for relative, value in files.items()
                if relative != _cfg.LAUNCHER.as_posix()
            }
            for relative, expected_hash in expected.items():
                _pld.check_file(path / relative, expected_hash)
            return True
        if slot == Path(_cfg.RECEIPT.name):
            return _pld.read_receipt(path) == files
        _pld.check_file(path, files[_cfg.LAUNCHER.as_posix()])
        return True
    except (OSError, _cfg.InstallError, UnicodeError):
        return False


def _slot_version(
    path: Path,
    slot: Path,
    old_files: dict[str, str],
    new_files: dict[str, str],
) -> Optional[str]:
    if slot == Path(_cfg.APP.name):
        matches_old = _slot_matches_expected(path, slot, old_files)
        matches_new = _slot_matches_expected(path, slot, new_files)
        if not matches_old and not matches_new:
            return None
        old_map = {
            Path(relative).relative_to(_cfg.APP).as_posix(): value
            for relative, value in old_files.items()
            if relative != _cfg.LAUNCHER.as_posix()
        }
        new_map = {
            Path(relative).relative_to(_cfg.APP).as_posix(): value
            for relative, value in new_files.items()
            if relative != _cfg.LAUNCHER.as_posix()
        }
        if matches_old and matches_new:
            if old_map == new_map:
                return "same"
            old_only = {key for key in old_map if key not in new_map}
            new_only = {key for key in new_map if key not in old_map}
            old_has_disjoint = any(_cfg.exists(path / rel) for rel in old_only)
            new_has_disjoint = any(_cfg.exists(path / rel) for rel in new_only)
            if old_map.keys() < new_map.keys() and not old_has_disjoint:
                return "new"
            if new_map.keys() < old_map.keys() and not new_has_disjoint:
                return "old"
            return None
        if matches_old:
            new_only = {key for key in new_map if key not in old_map}
            if any(_pld._matches_file_digest(path / rel, new_map[rel]) for rel in new_only):
                return None
            return "old"
        old_only = {key for key in old_map if key not in new_map}
        if any(_pld._matches_file_digest(path / rel, old_map[rel]) for rel in old_only):
            return None
        return "new"
    matches_old = _slot_matches_expected(path, slot, old_files)
    matches_new = _slot_matches_expected(path, slot, new_files)
    if matches_old and matches_new:
        return "same"
    if matches_old:
        return "old"
    if matches_new:
        return "new"
    return None


def _check_recovery_endpoint(prefix: Path, pending: Path, endpoint: Path) -> None:
    bound = pending if endpoint.is_relative_to(pending) else prefix
    _cfg.safe_parent_chain(bound, endpoint.parent)
    if not _cfg.exists(endpoint.parent) or not os.access(endpoint.parent, os.W_OK | os.X_OK):
        raise _cfg.InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(endpoint.parent))
    _pld.check_removable(endpoint.parent)
    info = endpoint.lstat()
    if _cfg.reparse_point(info) or stat.S_ISLNK(info.st_mode):
        raise _cfg.InstallError("恢复条目不是普通文件或目录，已停止：{}".format(endpoint))
    _pld.check_removable(endpoint)
    if stat.S_ISDIR(info.st_mode) and not os.access(endpoint, os.W_OK | os.X_OK):
        raise _cfg.InstallError("恢复目录缺少写入或执行权限，已保留暂存目录：{}".format(endpoint))


def _preflight_recovery_ops(
    prefix: Path,
    pending: Path,
    ops: list[_RecoveryOp],
    *,
    staged_launcher: Optional[str] = None,
) -> None:
    vacated: set[Path] = set()
    created: set[Path] = set()
    for kind, first, second in ops:
        if kind == "swap":
            _check_recovery_endpoint(prefix, pending, first)
            _check_recovery_endpoint(prefix, pending, second)
            continue
        if kind in {"restore", "restore_edit"}:
            if first not in created:
                _check_recovery_endpoint(prefix, pending, first)
            if second in vacated:
                raise _cfg.InstallError("恢复目标状态异常，已保留暂存目录：{}".format(second))
            if second not in created and _cfg.exists(second):
                _check_recovery_endpoint(prefix, pending, second)
            else:
                bound = pending if second.is_relative_to(pending) else prefix
                _cfg.safe_parent_chain(bound, second.parent)
                if not _cfg.exists(second.parent) or not os.access(second.parent, os.W_OK | os.X_OK):
                    raise _cfg.InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(second.parent))
                _pld.check_removable(second.parent)
            if second == prefix / _cfg.LAUNCHER and staged_launcher is not None:
                staged_path = prefix / staged_launcher
                if _cfg.exists(staged_path):
                    _check_recovery_endpoint(prefix, pending, staged_path)
            vacated.add(first)
            created.discard(first)
            created.add(second)
            continue
        if kind == "rmdir_empty":
            _check_recovery_endpoint(prefix, pending, first)
            continue
        if first not in created:
            _check_recovery_endpoint(prefix, pending, first)
        bound = pending if second.is_relative_to(pending) else prefix
        _cfg.safe_parent_chain(bound, second.parent)
        ancestor = second.parent
        while not _cfg.exists(ancestor):
            ancestor = ancestor.parent
        if not os.access(ancestor, os.W_OK | os.X_OK):
            raise _cfg.InstallError("恢复目标目录缺少写入或执行权限，已保留暂存目录：{}".format(ancestor))
        _pld.check_removable(ancestor)
        if second in created or (second not in vacated and _cfg.exists(second)):
            raise _cfg.InstallError("恢复目标已有文件，已保留暂存目录：{}".format(second))
        vacated.add(first)
        created.discard(first)
        vacated.discard(second)
        created.add(second)


def _preflight_recovery_moves(
    prefix: Path,
    pending: Path,
    moves: list[tuple[Path, Path]],
) -> None:
    _preflight_recovery_ops(prefix, pending, [("move", source, target) for source, target in moves])


def _preserve_cross_volume_source(
    prefix: Path,
    pending: Path,
    source: Path,
    expected_hash: str,
    rel_under_pending: Path,
    *,
    external_preserved: Optional[list[Path]] = None,
) -> tuple[Path, bool]:
    _cnf._recover_preserved_source_record_temp(prefix, pending, source, expected_hash)
    rec_path = pending / _cfg.PRESERVED_SOURCE_RECORD
    parsed_record = _cnf._parse_preserved_source_record(prefix, rec_path) if _cfg.exists(rec_path) else None
    if _cfg.exists(rec_path) and parsed_record is None:
        if not _cfg.regular(rec_path):
            raise _cfg.InstallError("跨卷恢复归档记录不是普通文件，已停止：{}".format(rec_path))
        if not _pld._matches_file_digest(source, expected_hash):
            raise _cfg.InstallError("跨卷恢复归档记录损坏且源对象无法安全重建：{}".format(source))
        _ulk._unlink_verified_regular_file(rec_path, pending)
    if not _pld._matches_file_digest(source, expected_hash):
        archived = _archive_concurrent_capture(
            pending,
            source,
            rel_under_pending,
            prefix=prefix,
            external_preserved=external_preserved,
        )
        return archived, True

    if _cfg.exists(rec_path):
        parsed = parsed_record
        if parsed is None:  # pragma: no cover - invalid records are removed above
            raise _cfg.InstallError("跨卷恢复归档记录格式不受支持：{}".format(rec_path))
        prev_arch, _, _, prev_root = parsed
        prev_arch_dir = prev_root / prev_arch.relative_to(prev_root).parts[0]
        if not _cfg.exists(prev_arch):
            with suppress(OSError, _cfg.InstallError):
                _cfg.safe_parent_chain(prev_root, prev_arch.parent)
                _fs._cleanup_empty_dirs_up_to(prev_arch.parent, prev_arch_dir)
            _ulk._unlink_verified_replaced_source(
                rec_path,
                _cfg.digest(rec_path.read_bytes()),
                pending,
                prefix=prefix,
            )
        elif not _pld._matches_file_digest(prev_arch, expected_hash):
            captured = _archive_concurrent_capture(
                pending,
                prev_arch,
                rel_under_pending,
                prefix=prefix,
                external_preserved=external_preserved,
            )
            with suppress(OSError, _cfg.InstallError):
                _cfg.safe_parent_chain(prev_root, prev_arch.parent)
                _fs._cleanup_empty_dirs_up_to(prev_arch.parent, prev_arch_dir)
            _ulk._unlink_verified_replaced_source(
                rec_path,
                _cfg.digest(rec_path.read_bytes()),
                pending,
                prefix=prefix,
            )
            return captured, True
        else:
            return prev_arch, False

    vol_root = _fs.preserved_directory(prefix, source=source)
    archive_dir = vol_root / f"{_cfg.PRESERVED_PREFIX}{uuid.uuid4().hex}"
    archive_file = archive_dir / rel_under_pending
    _cfg.safe_parent_chain(vol_root.parent, vol_root)
    created: list[Path] = []
    rec_created = False
    try:
        for directory in (archive_dir, *_fs._parent_dirs_between(archive_dir, archive_file.parent)):
            if not _cfg.exists(directory):
                directory.mkdir(mode=0o700)
                if sys.platform != "win32":
                    os.chmod(directory, 0o700)
                created.append(directory)
        payload = {
            "schema": 1,
            "archive": str(archive_file),
            "expected_hash": expected_hash,
            "slot": rel_under_pending.as_posix(),
        }
        _cnf._write_preserved_source_record(prefix, pending, payload)
        rec_created = True
        _fs._fsync_archive_move(archive_file.parent, vol_root, source.parent)
        _fs.rename_exclusive(source, archive_file)
        _fs._fsync_archive_move(archive_file.parent, vol_root, source.parent)
    except BaseException:
        if not _cfg.exists(archive_file):
            if rec_created and _cfg.exists(rec_path):
                with suppress(OSError, _cfg.InstallError):
                    _ulk._unlink_verified_replaced_source(
                        rec_path,
                        _cfg.digest(rec_path.read_bytes()),
                        pending,
                        prefix=prefix,
                    )
            for directory in reversed(created):
                with suppress(OSError):
                    directory.rmdir()
        raise

    if not _pld._matches_file_digest(archive_file, expected_hash):
        captured = _archive_concurrent_capture(
            pending,
            archive_file,
            rel_under_pending,
            prefix=prefix,
            external_preserved=external_preserved,
        )
        with suppress(OSError, _cfg.InstallError):
            _cfg.safe_parent_chain(vol_root, archive_file.parent)
            _fs._cleanup_empty_dirs_up_to(archive_file.parent, archive_dir)
        with suppress(OSError, _cfg.InstallError):
            if _cfg.exists(rec_path):
                _ulk._unlink_verified_replaced_source(
                    rec_path,
                    _cfg.digest(rec_path.read_bytes()),
                    pending,
                    prefix=prefix,
                )
        return captured, True
    return archive_file, False


def _execute_recovery_ops(
    ops: list[_RecoveryOp],
    *,
    cleanup_root: Path,
    prefix: Optional[Path] = None,
    old_files: Optional[dict[str, str]] = None,
    new_files: Optional[dict[str, str]] = None,
    concurrent_modified: Optional[set[Path]] = None,
    slot_contexts: Optional[dict[Path, _cfg._SlotRestoreContext]] = None,
    external_preserved: Optional[list[Path]] = None,
    preserved_sources: Optional[list[Path]] = None,
) -> None:
    completed: list[_RecoveryOp] = []
    created_dirs: list[Path] = []
    deferred_unlinks: list[tuple[Path, str, Path, Optional[Path], Optional[Path]]] = []
    deferred_preserved_sources: list[tuple[Path, str, Path, Path]] = []
    created_temp_copies: list[tuple[Path, str, Path]] = []
    irreversible_replace = False

    def mkdirs_for_target(target: Path) -> None:
        missing: list[Path] = []
        parent = target.parent
        while not _cfg.exists(parent) and parent != cleanup_root:
            missing.append(parent)
            parent = parent.parent
        dir_mode = 0o700 if target.is_relative_to(cleanup_root) else 0o755
        for directory in reversed(missing):
            directory.mkdir(mode=dir_mode)
            created_dirs.append(directory)

    def restore_versioned_slot(src: Path, live: Path, *, src_is_edit: bool) -> None:
        nonlocal irreversible_replace
        assert slot_contexts is not None
        assert old_files is not None and new_files is not None and concurrent_modified is not None
        ctx = slot_contexts[live]
        slot_kind = ctx.kind
        saved_dest = ctx.saved
        staged_slot = ctx.staged
        rel_under_pending = saved_dest.relative_to(cleanup_root)
        expected_src_hash = _cfg.digest(src.read_bytes()) if src_is_edit else None

        def matches_restored(path: Path) -> bool:
            if not src_is_edit:
                return _pld._matches_expected_slot_file(path, slot_kind, old_files)
            assert expected_src_hash is not None
            return _pld._matches_file_digest(path, expected_src_hash)

        def dispose_temp_copy(copy_path: Path, expected_hash: str) -> bool:
            """Unlink an untouched temp copy, or archive it if modified concurrently."""
            if not _cfg.exists(copy_path):
                return False
            if _pld._matches_file_digest(copy_path, expected_hash):
                try:
                    _ulk._unlink_verified_replaced_source(
                        copy_path,
                        expected_hash,
                        copy_path.parent,
                        prefix=prefix,
                    )
                    return False
                except (OSError, _cfg.InstallError):
                    if not _cfg.exists(copy_path):
                        return False
            _archive_concurrent_capture(
                cleanup_root,
                copy_path,
                rel_under_pending,
                prefix=prefix,
                external_preserved=external_preserved,
            )
            return True

        def archive_source_with_copy(
            source_path: Path,
            copy_path: Optional[Path] = None,
            copy_expected_hash: Optional[str] = None,
        ) -> None:
            if copy_path is not None:
                assert copy_expected_hash is not None
                copy_archived = dispose_temp_copy(copy_path, copy_expected_hash)
                if (
                    not copy_archived
                    or src_is_edit
                    or (_cfg.exists(source_path) and not _pld._matches_file_digest(source_path, copy_expected_hash))
                ):
                    if _cfg.exists(source_path):
                        _archive_concurrent_capture(
                            cleanup_root,
                            source_path,
                            rel_under_pending,
                            prefix=prefix,
                            external_preserved=external_preserved,
                        )
            elif _cfg.exists(source_path):
                _archive_concurrent_capture(
                    cleanup_root,
                    source_path,
                    rel_under_pending,
                    prefix=prefix,
                    external_preserved=external_preserved,
                )

        def stage_exdev_copy(
            copy_source: Path,
            target_copy: Path,
            raw: bytes,
            expected_h: str,
        ) -> None:
            _fs._write_copy_with_metadata(copy_source, target_copy, raw)
            created_temp_copies.append((target_copy, expected_h, target_copy.parent))

        def note_if_source_edited_before_copy(expected_h: str) -> None:
            nonlocal src_is_edit, expected_src_hash
            if not src_is_edit and expected_h != old_files[_cfg.LAUNCHER.as_posix()]:
                concurrent_modified.add(live)
                src_is_edit = True
                expected_src_hash = expected_h

        def stage_exdev_launcher_slot(copy_slot: Path) -> tuple[Path, str]:
            raw = src.read_bytes()
            expected_h = _cfg.digest(raw)
            note_if_source_edited_before_copy(expected_h)
            if _cfg.exists(copy_slot):
                if _pld._matches_file_digest(copy_slot, expected_h):
                    return copy_slot, expected_h
                if _pld._matches_expected_slot_file(copy_slot, "launcher", new_files):
                    _ulk._unlink_verified_replaced_source(
                        copy_slot,
                        new_files[_cfg.LAUNCHER.as_posix()],
                        copy_slot.parent,
                        prefix=prefix,
                    )
                    stage_exdev_copy(src, copy_slot, raw, expected_h)
                    return copy_slot, expected_h
                raise _cfg.InstallError("暂存启动器含未验证内容，已停止：{}".format(copy_slot))
            stage_exdev_copy(src, copy_slot, raw, expected_h)
            return copy_slot, expected_h

        def finish_if_live_missing() -> bool:
            if _cfg.exists(live):
                return False
            publish_src = src
            copied_src = False
            copied_h: Optional[str] = None
            try:
                _fs.rename_exclusive(publish_src, live)
            except FileExistsError:
                _archive_concurrent_capture(
                    cleanup_root,
                    src,
                    rel_under_pending,
                    prefix=prefix,
                    external_preserved=external_preserved,
                )
                concurrent_modified.add(live)
                return True
            except OSError as error:
                if error.errno != errno.EXDEV or slot_kind != "launcher":
                    raise
                if staged_slot.parent == live.parent:
                    copy_slot = staged_slot
                elif ctx.backup_launcher is not None and ctx.backup_launcher.parent == live.parent:
                    copy_slot = ctx.backup_launcher
                else:
                    copy_slot = live.parent / f"{_cfg.STAGED_LAUNCHER_PREFIX}{uuid.uuid4().hex}"
                publish_src, copied_h = stage_exdev_launcher_slot(copy_slot)
                copied_src = True
                try:
                    _fs.rename_exclusive(publish_src, live)
                except FileExistsError:
                    assert copied_h is not None
                    archive_source_with_copy(src, publish_src, copied_h)
                    concurrent_modified.add(live)
                    return True
            if not src_is_edit and not _pld._matches_expected_slot_file(live, slot_kind, old_files):
                concurrent_modified.add(live)
            completed.append(("move", publish_src, live))
            if copied_src:
                assert copied_h is not None
                deferred_preserved_sources.append((src, copied_h, live, rel_under_pending))
            return True

        if finish_if_live_missing():
            return

        swap_src = src
        copied_from_src: Optional[Path] = None
        copied_hash: Optional[str] = None
        if sys.platform == "darwin":
            swapped = False
            try:
                _fs._exchange_slot(src, live, slot_kind)
                swapped = True
            except OSError as error:
                if error.errno == errno.EXDEV and slot_kind == "launcher":
                    if staged_slot.parent != live.parent:
                        raise
                    swap_src, copied_hash = stage_exdev_launcher_slot(staged_slot)
                    copied_from_src = src
                    _fs._exchange_slot(swap_src, live, slot_kind)
                    swapped = True
                elif slot_kind != "receipt" or error.errno not in _fs._RENAME_SWAP_UNSUPPORTED_ERRNOS:
                    raise
            if swapped:
                if not _pld._matches_expected_slot_file(swap_src, slot_kind, new_files):
                    if matches_restored(live):
                        _fs._exchange_slot(swap_src, live, slot_kind)
                        if copied_from_src is not None:
                            assert copied_hash is not None
                            archive_source_with_copy(copied_from_src, swap_src, copied_hash)
                        else:
                            _archive_concurrent_capture(
                                cleanup_root,
                                swap_src,
                                rel_under_pending,
                                prefix=prefix,
                                external_preserved=external_preserved,
                            )
                    else:
                        _archive_concurrent_capture(
                            cleanup_root,
                            swap_src,
                            rel_under_pending,
                            prefix=prefix,
                            external_preserved=external_preserved,
                        )
                        if copied_from_src is not None:
                            assert copied_hash is not None
                            if src_is_edit or not _pld._matches_file_digest(copied_from_src, copied_hash):
                                _archive_concurrent_capture(
                                    cleanup_root,
                                    copied_from_src,
                                    rel_under_pending,
                                    prefix=prefix,
                                    external_preserved=external_preserved,
                                )
                    concurrent_modified.add(live)
                    return
                if not src_is_edit and not _pld._matches_expected_slot_file(live, slot_kind, old_files):
                    concurrent_modified.add(live)
                completed.append(("swap", swap_src, live))
                if copied_from_src is not None:
                    assert copied_hash is not None
                    deferred_preserved_sources.append((copied_from_src, copied_hash, live, rel_under_pending))
                if (
                    (swap_src == saved_dest or swap_src in ctx.archive_paths)
                    and staged_slot != swap_src
                    and not _cfg.exists(staged_slot)
                ):
                    try:
                        mkdirs_for_target(staged_slot)
                        _fs.rename_exclusive(swap_src, staged_slot)
                        completed.append(("move", swap_src, staged_slot))
                        if prefix is not None and swap_src in ctx.archive_paths:
                            _fs._cleanup_archive_source_dirs_if_moved(prefix, swap_src)
                    except OSError as move_err:
                        if move_err.errno != errno.EXDEV:
                            raise
                return

        if sys.platform not in {"darwin", "win32"}:
            raise _cfg.InstallError("当前平台不支持排他文件切换，已停止原地恢复。")

        if finish_if_live_missing():
            return
        if slot_kind == "launcher":
            if staged_slot.parent != live.parent:
                raise _cfg.InstallError("跨卷恢复启动器缺少同卷暂存路径：{}".format(live))
            if _cfg.exists(staged_slot) and staged_slot != swap_src and staged_slot != src:
                if _pld._matches_expected_slot_file(staged_slot, "launcher", new_files):
                    _ulk._unlink_verified_replaced_source(
                        staged_slot,
                        new_files[_cfg.LAUNCHER.as_posix()],
                        staged_slot.parent,
                        prefix=prefix,
                    )
                elif (
                    ctx.backup_launcher is None
                    or ctx.backup_launcher == swap_src
                    or ctx.backup_launcher == src
                    or _cfg.exists(ctx.backup_launcher)
                ):
                    raise _cfg.InstallError("暂存启动器含未验证内容，已停止：{}".format(staged_slot))
            if staged_slot != swap_src and staged_slot != src and not _cfg.exists(staged_slot):
                evict_path = staged_slot
            elif (
                ctx.backup_launcher is not None
                and ctx.backup_launcher != swap_src
                and ctx.backup_launcher != src
                and not _cfg.exists(ctx.backup_launcher)
            ):
                evict_path = ctx.backup_launcher
            else:
                evict_path = live.parent / f"{_cfg.STAGED_LAUNCHER_PREFIX}{uuid.uuid4().hex}"
        else:
            if staged_slot != swap_src and staged_slot != src and not _cfg.exists(staged_slot):
                evict_path = staged_slot
            else:
                evict_path = cleanup_root / f".recover-evict-{uuid.uuid4().hex}-{live.name}"

        mkdirs_for_target(evict_path)
        if sys.platform == "win32":
            # Like publication, rollback must capture the displaced bytes in
            # the same operation. A restart can reconcile both journal slots.
            _fs.replace_file_with_backup(swap_src, live, evict_path)
            irreversible_replace = True
            captured_hash = _pld._verified_slot_digest(evict_path, slot_kind, new_files)
            if captured_hash is None:
                captured = evict_path
                if matches_restored(live):
                    _fs.replace_file_with_backup(evict_path, live, swap_src)
                    captured = swap_src
                _archive_concurrent_capture(
                    cleanup_root, captured, rel_under_pending,
                    prefix=prefix, external_preserved=external_preserved,
                )
                concurrent_modified.add(live)
                return
            if not matches_restored(live):
                concurrent_modified.add(live)
            if evict_path != staged_slot:
                deferred_unlinks.append(
                    (evict_path, captured_hash, evict_path.parent, live, rel_under_pending)
                )
            return

        # Only the receipt can temporarily move aside. A dispatcher can
        # select a complete release without it. No command uses this path.
        assert slot_kind == "receipt"
        try:
            _fs.rename_exclusive(live, evict_path)
        except FileNotFoundError:
            if finish_if_live_missing():
                return
            raise

        def archive_receipt(path: Path) -> None:
            _archive_concurrent_capture(
                cleanup_root, path, rel_under_pending,
                prefix=prefix, external_preserved=external_preserved,
            )

        if not _pld._matches_expected_slot_file(evict_path, slot_kind, new_files):
            try:
                _fs.rename_exclusive(evict_path, live)
            except FileExistsError:
                archive_receipt(evict_path)
            archive_receipt(swap_src)
            concurrent_modified.add(live)
            return
        try:
            _fs.rename_exclusive(swap_src, live)
        except FileExistsError:
            archive_receipt(swap_src)
            if _cfg.exists(evict_path):
                cur_evict_hash = _pld._verified_slot_digest(evict_path, slot_kind, new_files)
                if cur_evict_hash is None:
                    archive_receipt(evict_path)
                elif evict_path != staged_slot:
                    deferred_unlinks.append(
                        (evict_path, cur_evict_hash, evict_path.parent, live, rel_under_pending)
                    )
            concurrent_modified.add(live)
            return
        except OSError:
            with suppress(OSError):
                if not _cfg.exists(live):
                    _fs.rename_exclusive(evict_path, live)
            raise

        completed.append(("move", live, evict_path))
        completed.append(("move", swap_src, live))
        if prefix is not None and swap_src in ctx.archive_paths:
            _fs._cleanup_archive_source_dirs_if_moved(prefix, swap_src)

        if _cfg.exists(evict_path):
            post_evict_hash = _pld._verified_slot_digest(evict_path, slot_kind, new_files)
            if post_evict_hash is None:
                vacated = False
                try:
                    _fs.rename_exclusive(live, swap_src)
                    vacated = True
                except OSError:
                    pass
                if vacated:
                    completed.pop()
                    completed.pop()
                    try:
                        _fs.rename_exclusive(evict_path, live)
                    except FileExistsError:
                        _archive_concurrent_capture(
                            cleanup_root,
                            evict_path,
                            rel_under_pending,
                            prefix=prefix,
                            external_preserved=external_preserved,
                        )
                else:
                    _archive_concurrent_capture(
                        cleanup_root,
                        evict_path,
                        rel_under_pending,
                        prefix=prefix,
                        external_preserved=external_preserved,
                    )
                if vacated:
                    archive_receipt(swap_src)
                concurrent_modified.add(live)
                return
            if evict_path != staged_slot or evict_path.name.startswith(".recover-evict-"):
                deferred_unlinks.append(
                    (evict_path, post_evict_hash, evict_path.parent, live, rel_under_pending)
                )
        if not src_is_edit and not _pld._matches_expected_slot_file(live, slot_kind, old_files):
            concurrent_modified.add(live)

    try:
        for kind, first, second in ops:
            if kind in {"restore", "restore_edit"}:
                restore_versioned_slot(first, second, src_is_edit=(kind == "restore_edit"))
                continue
            if kind == "swap":
                _fs.rename_swap(first, second)
                completed.append((kind, first, second))
                continue
            if kind == "rmdir_empty":
                first.rmdir()
                completed.append((kind, first, second))
                continue
            mkdirs_for_target(second)
            try:
                _fs.rename_exclusive(first, second)
                completed.append((kind, first, second))
            except FileExistsError:
                if (
                    slot_contexts is not None
                    and second in slot_contexts
                    and old_files is not None
                    and concurrent_modified is not None
                ):
                    rel_pending = slot_contexts[second].saved.relative_to(cleanup_root)
                    _archive_concurrent_capture(
                        cleanup_root,
                        first,
                        rel_pending,
                        prefix=prefix,
                        external_preserved=external_preserved,
                    )
                    concurrent_modified.add(second)
                    continue
                raise
        for path, expected_hash, label_root, conflict_live, conflict_rel in deferred_unlinks:
            if not _cfg.exists(path):
                continue
            if conflict_live is not None and conflict_rel is not None and concurrent_modified is not None:
                if _pld._matches_file_digest(path, expected_hash):
                    try:
                        _ulk._unlink_verified_replaced_source(
                            path,
                            expected_hash,
                            label_root,
                            prefix=prefix,
                        )
                        continue
                    except (OSError, _cfg.InstallError):
                        if not _cfg.exists(path):
                            continue
                _archive_concurrent_capture(
                    cleanup_root,
                    path,
                    conflict_rel,
                    prefix=prefix,
                    external_preserved=external_preserved,
                )
                concurrent_modified.add(conflict_live)
            else:
                _ulk._unlink_verified_replaced_source(
                    path,
                    expected_hash,
                    label_root,
                    prefix=prefix,
                )
        for src_path, expected_h, conflict_live, conflict_rel in deferred_preserved_sources:
            if not _cfg.exists(src_path):
                continue
            assert prefix is not None
            archived_path, was_modified = _preserve_cross_volume_source(
                prefix,
                cleanup_root,
                src_path,
                expected_h,
                conflict_rel,
                external_preserved=external_preserved,
            )
            if was_modified:
                if external_preserved is not None and not archived_path.is_relative_to(cleanup_root):
                    if archived_path not in external_preserved:
                        external_preserved.append(archived_path)
                if concurrent_modified is not None:
                    concurrent_modified.add(conflict_live)
            elif preserved_sources is not None and archived_path not in preserved_sources:
                preserved_sources.append(archived_path)
    except (OSError, _cfg.InstallError, KeyboardInterrupt):
        if not irreversible_replace:
            for kind, first, second in reversed(completed):
                with suppress(OSError, _cfg.InstallError):
                    if kind == "swap":
                        if slot_contexts and second in slot_contexts:
                            _fs._exchange_slot(first, second, slot_contexts[second].kind)
                        else:
                            _fs.rename_swap(first, second)
                    elif kind == "move":
                        _fs.rename_exclusive(second, first)
            for copy_path, expected_h, label_root in reversed(created_temp_copies):
                with suppress(OSError, _cfg.InstallError):
                    if _cfg.exists(copy_path):
                        _ulk._unlink_verified_replaced_source(
                            copy_path,
                            expected_h,
                            label_root,
                            prefix=prefix,
                        )
            for directory in reversed(created_dirs):
                with suppress(OSError):
                    directory.rmdir()
        raise


def _execute_recovery_moves(moves: list[tuple[Path, Path]], *, cleanup_root: Path) -> None:
    _execute_recovery_ops(
        [("move", source, target) for source, target in moves],
        cleanup_root=cleanup_root,
    )


def _code_dir_matches_files(code_dir: Path, code_rel: Path, files: dict[str, str]) -> bool:
    try:
        code_prefix = _cfg.APP / code_rel
        expected = {
            Path(relative).relative_to(code_prefix).as_posix(): value
            for relative, value in files.items()
            if Path(relative).is_relative_to(code_prefix)
        }
        info = code_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
            return False
        allowed_subdirs = set() if code_rel == Path("daily_fortune") else {code_dir / "daily_fortune"}
        actual: set[str] = set()
        for current, directories, names in os.walk(code_dir, followlinks=False):
            for name in directories:
                subdir = Path(current) / name
                if subdir not in allowed_subdirs:
                    return False
                sub_info = subdir.lstat()
                if not stat.S_ISDIR(sub_info.st_mode) or stat.S_ISLNK(sub_info.st_mode) or _cfg.reparse_point(sub_info):
                    return False
            actual.update((Path(current) / name).relative_to(code_dir).as_posix() for name in names)
        if actual != expected.keys():
            return False
        return all(_pld._matches_file_digest(code_dir / rel, expected_hash) for rel, expected_hash in expected.items())
    except (OSError, _cfg.InstallError, UnicodeError):
        return False


def _archive_concurrent_capture(
    pending: Path,
    source: Path,
    rel_under_pending: Path,
    *,
    prefix: Optional[Path] = None,
    external_preserved: Optional[list[Path]] = None,
) -> Path:
    archive_root = pending / ".preserved-concurrent-edit"
    _cfg.safe_parent_chain(pending, archive_root)
    archive_root.mkdir(mode=0o700, exist_ok=True)
    target = archive_root / rel_under_pending
    if _cfg.exists(target):
        target = target.with_name(f"{target.name}-{uuid.uuid4().hex}")
    _cfg.safe_parent_chain(archive_root, target.parent)
    created_sub: list[Path] = []
    for directory in _fs._parent_dirs_between(archive_root, target.parent):
        if not _cfg.exists(directory):
            directory.mkdir(mode=0o700)
            if sys.platform != "win32":
                os.chmod(directory, 0o700)
            created_sub.append(directory)
    try:
        _fs.rename_exclusive(source, target)
    except OSError as error:
        for directory in reversed(created_sub):
            with suppress(OSError):
                directory.rmdir()
        if error.errno != errno.EXDEV:
            raise
        eff_prefix = prefix
        if eff_prefix is None:
            eff_prefix = pending.parents[2] if pending.parent.name == _cfg.BASE.name and len(pending.parents) >= 3 else pending.parent
        def register_external(path: Path) -> None:
            _cnf._record_external_preserved(archive_root, path)
            if external_preserved is not None and path not in external_preserved:
                external_preserved.append(path)
        ext_target = _fs._archive_preserved_on_source_volume(
            eff_prefix,
            source,
            rel_under_pending,
            before_move=register_external,
        )
        return ext_target
    if prefix is not None:
        _fs._cleanup_archive_source_dirs_if_moved(prefix, source)
    return target


def _switch_versioned_file(
    prefix: Path,
    pending: Path,
    *,
    kind: str,
    staged_source: Path,
    live: Path,
    saved_dest: Path,
    old_files: dict[str, str],
    new_files: dict[str, str],
    backup_id: Optional[str] = None,
) -> None:
    def format_archived_label(archived: Path) -> str:
        if archived.is_relative_to(pending):
            return archived.relative_to(pending).as_posix()
        return str(archived)

    _cfg.safe_parent_chain(prefix, live.parent)
    if not _cfg.regular(live):
        raise _cfg.InstallError("文件已改动、缺失或为符号链接：{}".format(live))
    if sys.platform == "darwin":
        swapped = False
        try:
            _fs._exchange_slot(staged_source, live, kind, publishing=True)
            swapped = True
        except OSError as error:
            if kind != "receipt" or error.errno not in _fs._RENAME_SWAP_UNSUPPORTED_ERRNOS:
                raise
        if swapped:
            if not _pld._matches_expected_slot_file(staged_source, kind, old_files):
                if _pld._matches_expected_slot_file(live, kind, new_files):
                    _fs._exchange_slot(staged_source, live, kind)
                    if not _pld._matches_expected_slot_file(staged_source, kind, new_files):
                        archived = _archive_concurrent_capture(
                            pending,
                            staged_source,
                            saved_dest.relative_to(pending),
                            prefix=prefix,
                        )
                        raise _cfg._ConcurrentModificationError(
                            "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将另一份修改归档至恢复目录（{}）".format(
                                live,
                                format_archived_label(archived),
                            )
                        )
                else:
                    _archive_concurrent_capture(
                        pending,
                        staged_source,
                        saved_dest.relative_to(pending),
                        prefix=prefix,
                    )
                raise _cfg._ConcurrentModificationError(
                    "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
                )
            _cfg.safe_parent_chain(pending, saved_dest.parent)
            try:
                _fs.rename_exclusive(staged_source, saved_dest)
            except OSError as error:
                if error.errno != errno.EXDEV or kind != "launcher":
                    raise
                swap_captured_raw = staged_source.read_bytes()
                if _cfg.digest(swap_captured_raw) != old_files[_cfg.LAUNCHER.as_posix()]:
                    if _pld._matches_expected_slot_file(live, kind, new_files):
                        _fs._exchange_slot(staged_source, live, kind)
                        if _pld._matches_expected_slot_file(staged_source, kind, new_files):
                            raise _cfg._ConcurrentModificationError(
                                "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
                            ) from error
                    archived = _archive_concurrent_capture(
                        pending,
                        staged_source,
                        saved_dest.relative_to(pending),
                        prefix=prefix,
                    )
                    raise _cfg._ConcurrentModificationError(
                        "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将另一份修改归档至恢复目录（{}）".format(
                            live,
                            format_archived_label(archived),
                        )
                    ) from error
                _fs._write_copy_with_metadata(staged_source, saved_dest, swap_captured_raw)
                archived_old = _fs._archive_launcher_on_volume(prefix, staged_source, backup_id=backup_id)
                if not _pld._matches_expected_slot_file(archived_old, kind, old_files):
                    raise _cfg._ConcurrentModificationError(
                        "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
                    ) from error
            return

    if sys.platform not in {"darwin", "win32"}:
        raise _cfg.InstallError("当前平台不支持排他文件切换，已停止原地更新。")

    _cfg.safe_parent_chain(pending, saved_dest.parent)
    if sys.platform == "win32":
        if (
            not _pld._matches_expected_slot_file(live, kind, old_files)
            or not _pld._matches_expected_slot_file(staged_source, kind, new_files)
        ):
            raise _cfg._ConcurrentModificationError(
                "受管文件在原子切换前发生变化，已停止更新：{}".format(live)
            )
        _fs.replace_file_with_backup(staged_source, live, saved_dest)
        if (
            not _pld._matches_expected_slot_file(saved_dest, kind, old_files)
            or not _pld._matches_expected_slot_file(live, kind, new_files)
        ):
            raise _cfg._ConcurrentModificationError(
                "受管文件在 Windows 原子切换期间发生变化，已停止更新：{}".format(live)
            )
        return

    # Only the non-executable receipt may use two exclusive renames.
    assert kind == "receipt"
    _fs.rename_exclusive(live, saved_dest)
    if not _pld._matches_expected_slot_file(saved_dest, kind, old_files):
        try:
            _fs.rename_exclusive(saved_dest, live)
        except FileExistsError as conflict:
            archived = _archive_concurrent_capture(
                pending,
                saved_dest,
                saved_dest.relative_to(pending),
                prefix=prefix,
            )
            raise _cfg._ConcurrentModificationError(
                "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将先前修改归档至恢复目录（{}）".format(
                    live,
                    format_archived_label(archived),
                )
            ) from conflict
        raise _cfg._ConcurrentModificationError("受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live))

    try:
        _fs.rename_exclusive(staged_source, live)
    except FileExistsError as conflict:
        archived = _archive_concurrent_capture(
            pending,
            saved_dest,
            saved_dest.relative_to(pending),
            prefix=prefix,
        )
        raise _cfg._ConcurrentModificationError(
            "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将旧副本归档至恢复目录（{}）".format(
                live,
                format_archived_label(archived),
            )
        ) from conflict

    def restore_edited_capture(edit_path: Path) -> None:
        vacated = False
        try:
            _fs.rename_exclusive(live, staged_source)
            vacated = True
        except OSError:
            pass
        if vacated and _pld._matches_expected_slot_file(staged_source, kind, new_files):
            try:
                _fs.rename_exclusive(edit_path, live)
            except FileExistsError as conflict:
                archived = _archive_concurrent_capture(
                    pending,
                    edit_path,
                    saved_dest.relative_to(pending),
                    prefix=prefix,
                )
                raise _cfg._ConcurrentModificationError(
                    "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将先前修改归档至恢复目录（{}）".format(
                        live,
                        format_archived_label(archived),
                    )
                ) from conflict
            raise _cfg._ConcurrentModificationError(
                "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
            )
        if vacated:
            try:
                _fs.rename_exclusive(staged_source, live)
            except OSError:
                with suppress(OSError, _cfg.InstallError):
                    _archive_concurrent_capture(
                        pending,
                        staged_source,
                        saved_dest.relative_to(pending),
                        prefix=prefix,
                    )
        archived = _archive_concurrent_capture(
            pending,
            edit_path,
            saved_dest.relative_to(pending),
            prefix=prefix,
        )
        raise _cfg._ConcurrentModificationError(
            "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将先前修改归档至恢复目录（{}）".format(
                live,
                format_archived_label(archived),
            )
        )

    if not _pld._matches_expected_slot_file(saved_dest, kind, old_files):
        restore_edited_capture(saved_dest)


def _plan_versioned_slot(
    *,
    kind: str,
    changed: bool,
    live: Path,
    saved: Path,
    staged: Path,
    extra_bin_temps: tuple[Path, ...],
    old_files: dict[str, str],
    new_files: dict[str, str],
    concurrent_modified: set[Path],
    concurrent_abort: bool,
    pending_root: Optional[Path] = None,
    concurrent_archives: Optional[list[tuple[Path, Path]]] = None,
) -> Optional[tuple[str, Path, Path]]:
    """Return ('restore'|'restore_edit'|'move', src, dst) or None if no change needed."""
    if not changed:
        if _pld._matches_expected_slot_file(live, kind, old_files):
            return None
        if concurrent_abort and _cfg.exists(live) and _cfg.regular(live):
            concurrent_modified.add(live)
            return None
        raise _cfg.InstallError("文件已改动、缺失或为符号链接：{}".format(live))

    def collect_modified_candidates(cands: list[Path] | tuple[Path, ...]) -> list[Path]:
        found: list[Path] = []
        seen: set[Path] = set()
        for cand in cands:
            if (
                cand not in seen
                and _cfg.exists(cand)
                and _cfg.regular(cand)
                and not _pld._matches_expected_slot_file(cand, kind, old_files)
                and not _pld._matches_expected_slot_file(cand, kind, new_files)
            ):
                seen.add(cand)
                found.append(cand)
        return found

    if _cfg.exists(live) and _pld._matches_expected_slot_file(live, kind, old_files):
        live_mod_cands = collect_modified_candidates((saved, *extra_bin_temps))
        if live_mod_cands and pending_root is not None and concurrent_archives is not None:
            rel_under_pending = saved.relative_to(pending_root)
            for cand in live_mod_cands:
                concurrent_archives.append((cand, rel_under_pending))
            concurrent_modified.add(live)
            return None
        if (
            _cfg.exists(saved)
            and saved != staged
            and not _cfg.exists(staged)
            and not _pld._matches_expected_slot_file(saved, kind, old_files)
            and _pld._matches_expected_slot_file(saved, kind, new_files)
        ):
            return ("move", saved, staged)
        return None

    live_is_new = _cfg.exists(live) and _pld._matches_expected_slot_file(live, kind, new_files)
    live_missing = not _cfg.exists(live)
    if live_missing or live_is_new:
        modified_candidates = [saved, *(cand for cand in extra_bin_temps if cand != staged)]
        if live_is_new:
            modified_candidates.append(staged)
        mod_cands = collect_modified_candidates(modified_candidates)
        if mod_cands:
            if len(mod_cands) > 1 and pending_root is not None and concurrent_archives is not None:
                rel_under_pending = saved.relative_to(pending_root)
                for extra_cand in mod_cands[1:]:
                    concurrent_archives.append((extra_cand, rel_under_pending))
            concurrent_modified.add(live)
            return ("restore_edit", mod_cands[0], live)

        for cand in (*extra_bin_temps, saved, staged):
            if _cfg.exists(cand) and _pld._matches_expected_slot_file(cand, kind, old_files):
                return ("restore", cand, live)
        label = "安装清单在操作期间发生变化：{}" if kind == "receipt" else "文件已改动、缺失或为符号链接：{}"
        raise _cfg.InstallError(label.format(live if _cfg.exists(live) else saved))

    old_cands = [
        cand
        for cand in (*extra_bin_temps, saved, staged)
        if _cfg.exists(cand) and _pld._matches_expected_slot_file(cand, kind, old_files)
    ]
    mod_cands = collect_modified_candidates((saved, *extra_bin_temps, staged))
    if old_cands:
        if _cfg.regular(live) and pending_root is not None and concurrent_archives is not None:
            rel_under_pending = saved.relative_to(pending_root)
            for cand in (*old_cands, *mod_cands):
                concurrent_archives.append((cand, rel_under_pending))
            concurrent_modified.add(live)
            return None
        raise _cfg.InstallError("文件已改动、缺失或为符号链接：{}".format(live))
    if mod_cands and _cfg.regular(live) and pending_root is not None and concurrent_archives is not None:
        rel_under_pending = saved.relative_to(pending_root)
        for cand in mod_cands:
            concurrent_archives.append((cand, rel_under_pending))
        concurrent_modified.add(live)
        return None
    if _cfg.regular(live) and not _cfg.exists(saved):
        concurrent_modified.add(live)
        return None
    raise _cfg.InstallError("文件已改动、缺失或为符号链接：{}".format(live))


def _reconcile_preserved_source_record(
    prefix: Path,
    pending: Path,
    concurrent_modified: set[Path],
    external_preserved: list[Path],
    preserved_sources: list[Path],
    expected_launcher_hash: Optional[str] = None,
) -> None:
    rec_path = pending / _cfg.PRESERVED_SOURCE_RECORD
    if not _cfg.exists(rec_path):
        return
    parsed = _cnf._parse_preserved_source_record(prefix, rec_path)
    if parsed is None:
        if (
            expected_launcher_hash is not None
            and _cfg.regular(rec_path)
            and _pld._matches_file_digest(
                pending / _cfg.LAUNCHER,
                expected_launcher_hash,
            )
        ):
            _ulk._unlink_verified_regular_file(rec_path, pending)
            return
        raise _cfg.InstallError("跨卷恢复归档记录损坏：{}".format(rec_path))
    arch_file, exp_hash, slot, matched_root = parsed
    arch_dir = matched_root / arch_file.relative_to(matched_root).parts[0]
    if _cfg.exists(arch_file):
        _cfg.safe_parent_chain(matched_root, arch_file.parent)
        if _pld._matches_file_digest(arch_file, exp_hash):
            if arch_file not in preserved_sources:
                preserved_sources.append(arch_file)
            return
        _archive_concurrent_capture(
            pending,
            arch_file,
            Path(slot),
            prefix=prefix,
            external_preserved=external_preserved,
        )
        concurrent_modified.add(prefix / slot)
    with suppress(OSError, _cfg.InstallError):
        _cfg.safe_parent_chain(matched_root, arch_file.parent)
        _fs._cleanup_empty_dirs_up_to(arch_file.parent, arch_dir)
    _ulk._unlink_verified_replaced_source(
        rec_path,
        _cfg.digest(rec_path.read_bytes()),
        pending,
        prefix=prefix,
    )


def _collect_preserved_concurrent_targets(
    prefix: Path,
    pending: Path,
    concurrent_modified: set[Path],
    external_preserved: list[Path],
    *,
    old_files: Optional[dict[str, str]] = None,
) -> None:
    conflict_root = pending / ".preserved-concurrent-edit"
    if not _cfg.exists(conflict_root):
        return
    unattributed_historical: list[Path] = []
    historical_conflicts: list[Path] = []
    for ext_path in _cnf._read_external_preserved_records(
        prefix,
        pending,
        unattributed_historical=unattributed_historical,
        historical_conflicts=historical_conflicts,
    ):
        _cnf._record_external_preserved(conflict_root, ext_path)
        if ext_path not in external_preserved:
            external_preserved.append(ext_path)
        concurrent_modified.add(prefix / _cfg.LAUNCHER)
    for historical_path in historical_conflicts:
        concurrent_modified.add(prefix / _cfg.LAUNCHER)
    for historical_path in unattributed_historical:
        _cnf._record_historical_external_pending(conflict_root, historical_path)
        _cnf._record_historical_external_preserved(conflict_root, historical_path)
        concurrent_modified.add(prefix / _cfg.LAUNCHER)
    reported_paths = set(
        _cnf._read_preserved_path_record(
            conflict_root,
            _cfg.HISTORICAL_EXTERNAL_REPORTED_RECORD,
            "历史保留已提示路径",
        )
    )
    for historical_path in _cnf._read_preserved_path_record(
        conflict_root,
        _cfg.HISTORICAL_EXTERNAL_PENDING_RECORD,
        "历史保留待提示路径",
    ):
        if historical_path in reported_paths:
            _cnf._remove_historical_external_pending(conflict_root, historical_path)
            continue
        validated_historical = _cnf._validated_preserved_path(
            prefix,
            historical_path,
        )
        if validated_historical is None:
            missing_safely = False
            if (
                historical_path.is_absolute()
                and ".." not in historical_path.parts
                and historical_path.is_relative_to(prefix)
            ):
                try:
                    _cfg.safe_parent_chain(prefix, historical_path.parent)
                except (OSError, RuntimeError, _cfg.InstallError):
                    missing_safely = False
                else:
                    try:
                        historical_path.lstat()
                    except FileNotFoundError:
                        missing_safely = True
                    except OSError:
                        missing_safely = False
            if missing_safely:
                print(
                    "历史冲突归档已不在原位置，已记录该状态：{}".format(
                        historical_path
                    ),
                    file=sys.stderr,
                    flush=True,
                )
                _cnf._record_historical_external_reported(
                    conflict_root,
                    historical_path,
                )
                _cnf._remove_historical_external_pending(
                    conflict_root,
                    historical_path,
                )
                continue
            raise _cfg.InstallError(
                "历史冲突归档待提示路径不可读取或不安全：{}".format(
                    historical_path
                )
            )
        print(
            "发现归属不明的早期冲突归档（可能来自旧事务，不作为本轮编辑，请人工核对）：{}".format(
                validated_historical
            ),
            file=sys.stderr,
            flush=True,
        )
        _cnf._record_historical_external_reported(
            conflict_root,
            validated_historical,
        )
        _cnf._remove_historical_external_pending(
            conflict_root,
            historical_path,
        )
    for root_dir, _, filenames in os.walk(conflict_root, followlinks=False):
        for filename in filenames:
            full = Path(root_dir) / filename
            if full.parent == conflict_root and filename in _cfg._CONFLICT_METADATA_RECORDS:
                continue
            rel = full.relative_to(conflict_root)
            slot = _cnf._managed_slot_for_archived_relative(rel, old_files)
            if slot is not None:
                concurrent_modified.add(prefix / slot)


def _emit_preserved_sources(preserved_sources: list[Path] | tuple[Path, ...], *, stream=None) -> None:
    out = sys.stdout if stream is None else stream
    seen: set[Path] = set()
    for path in preserved_sources:
        if path in seen or not _cfg.exists(path):
            continue
        seen.add(path)
        print("跨卷恢复已保留原启动器对象至：{}".format(path), file=out)


def _raise_recovered_concurrent_abort(
    prefix: Path,
    pending: Path,
    *,
    journal: _cfg._Journal,
    old_files: dict[str, str],
    new_files: dict[str, str],
    concurrent_modified: set[Path],
    external_preserved: tuple[Path, ...] = (),
    preserved_sources: tuple[Path, ...] = (),
) -> None:
    managed_targets = {prefix / rel for rel in old_files} | {prefix / _cfg.RECEIPT}
    conflict_delivery_paths: list[Path] = []
    seen_delivery: set[Path] = set()
    live_delivery_paths: set[Path] = set()

    def collect(candidate: Path, *, is_live: bool) -> None:
        if candidate in seen_delivery:
            return
        seen_delivery.add(candidate)
        if is_live:
            live_delivery_paths.add(candidate)
        conflict_delivery_paths.append(candidate)

    for live_path in sorted(concurrent_modified):
        if live_path in managed_targets and _cfg.regular(live_path):
            collect(live_path, is_live=True)
    for ext_path in external_preserved:
        collect(ext_path, is_live=False)
    for ext_path in _cnf._read_external_preserved_records(prefix, pending):
        collect(ext_path, is_live=False)
    for src_path in preserved_sources:
        collect(src_path, is_live=False)
    conflict_root = pending / ".preserved-concurrent-edit"
    if _cfg.exists(conflict_root):
        for root_dir, _, filenames in os.walk(conflict_root, followlinks=False):
            for filename in sorted(filenames):
                candidate = Path(root_dir) / filename
                if candidate.parent == conflict_root and filename in _cfg._CONFLICT_METADATA_RECORDS:
                    continue
                if _cfg.regular(candidate):
                    collect(candidate, is_live=False)
    has_internal = any(
        item.is_relative_to(pending) for item in conflict_delivery_paths
    )
    conflict_delivery_id = _cnf._ensure_conflict_transaction_id(
        pending,
        journal,
        write_marker=has_internal,
    )
    _cnf._stage_conflict_delivery(
        prefix,
        pending,
        conflict_delivery_paths,
        transaction_id=conflict_delivery_id,
        old_files=old_files,
        live_paths=live_delivery_paths,
    )
    retired_dest = _cln.retire_change(
        prefix,
        pending,
        old_files=old_files,
        new_files=new_files,
        staged_launcher=journal.staged_launcher,
        backup_launcher=journal.backup_launcher,
        backup_id=journal.backup_id,
        phase="recovered",
        conflict_delivery_id=conflict_delivery_id,
    )
    _cnf._replay_conflict_deliveries(prefix)
    surviving: list[Path] = []
    detail_root = retired_dest if retired_dest is not None else pending
    if retired_dest is not None:
        retired_conflict_root = retired_dest / ".preserved-concurrent-edit"
        if _cfg.exists(retired_conflict_root):
            for root_dir, _, filenames in os.walk(retired_conflict_root, followlinks=False):
                for filename in sorted(filenames):
                    if (
                        filename in _cfg._CONFLICT_METADATA_RECORDS
                        and Path(root_dir) == retired_conflict_root
                    ):
                        continue
                    surviving.append(Path(root_dir) / filename)
        for ext_path in _cnf._read_external_preserved_records(prefix, retired_dest):
            if _cfg.exists(ext_path):
                surviving.append(ext_path)
    for ext_path in external_preserved:
        if _cfg.exists(ext_path):
            surviving.append(ext_path)
    for src_arch in preserved_sources:
        if _cfg.exists(src_arch):
            surviving.append(src_arch)
    archived_edits: list[str] = []
    original_references: list[str] = []
    unknown_files: list[str] = []
    seen_surviving: set[Path] = set()
    for item in surviving:
        if item in seen_surviving:
            continue
        seen_surviving.add(item)
        role, _slot, _original_hash = _cnf._classify_conflict_file(
            item,
            prefix=prefix,
            pending=detail_root,
            old_files=old_files,
            is_live=False,
        )
        if role == "original_reference":
            original_references.append(str(item))
        elif role == "preserved_edit":
            archived_edits.append(str(item))
        else:
            unknown_files.append(str(item))
    archived_edits.sort()
    original_references.sort()
    unknown_files.sort()
    live_edits: list[str] = []
    live_unchanged: list[str] = []
    live_other: list[str] = []
    for live_item in sorted(concurrent_modified):
        if live_item not in managed_targets:
            continue
        live_role, _live_slot, _live_orig = _cnf._classify_conflict_file(
            live_item,
            prefix=prefix,
            pending=detail_root,
            old_files=old_files,
            is_live=True,
        )
        if live_role == "current_edit":
            live_edits.append(str(live_item))
        elif live_role == "current_reference":
            live_unchanged.append(str(live_item))
        else:
            live_other.append(str(live_item))
    summary_parts: list[str] = []
    if live_edits:
        summary_parts.append("现行受管文件编辑：{}".format("、".join(live_edits)))
    if live_unchanged:
        summary_parts.append(
            "涉及受管文件（现行内容与原清单一致）：{}".format("、".join(live_unchanged))
        )
    elif not live_edits:
        fallback_live = live_other or sorted(str(p) for p in concurrent_modified)
        summary_parts.append("涉及文件：{}".format("、".join(fallback_live)))
    if archived_edits:
        summary_parts.append("归档编辑已保留至：{}".format("、".join(archived_edits)))
    if original_references:
        summary_parts.append(
            "原始清单参考副本（未被修改）：{}".format("、".join(original_references))
        )
    if unknown_files:
        summary_parts.append(
            "附带未知文件（与受管清单无关，已原样保留）：{}".format("、".join(unknown_files))
        )
    elif (
        not archived_edits
        and not original_references
        and retired_dest is not None
        and _cfg.exists(retired_dest / ".preserved-concurrent-edit")
    ):
        summary_parts.append("冲突目录已保留至：{}".format(retired_dest))
    has_preserved_summary = bool(
        archived_edits or original_references or unknown_files
        or (retired_dest is not None and _cfg.exists(retired_dest / ".preserved-concurrent-edit"))
    )
    if has_preserved_summary:
        guidance = "请人工比对上述位置与现行文件后，按原清单恢复受管文件，再重试 install / update / uninstall。"
    else:
        guidance = "请核对并恢复受管文件后重试。"
    raise _cfg._ConcurrentModificationError(
        "受管文件在更新期间被外部修改，已退出未完成事务（{}）。{}".format(
            "；".join(summary_parts),
            guidance,
        )
    )


def _finalize_recovered_source_launcher(
    prefix: Path,
    pending: Path,
    saved_launcher: Path,
    live_launcher: Path,
    *,
    journal: _cfg._Journal,
    old_files: dict[str, str],
    new_files: dict[str, str],
    launcher_changed: bool,
    concurrent_modified: set[Path],
    external_preserved: list[Path],
    preserved_sources: list[Path],
) -> None:
    if not launcher_changed or not _cfg.exists(saved_launcher):
        return
    archived_p, was_mod = _preserve_cross_volume_source(
        prefix,
        pending,
        saved_launcher,
        old_files[_cfg.LAUNCHER.as_posix()],
        _cfg.LAUNCHER,
        external_preserved=external_preserved,
    )
    if was_mod:
        if not archived_p.is_relative_to(pending) and archived_p not in external_preserved:
            external_preserved.append(archived_p)
        concurrent_modified.add(live_launcher)
        _raise_recovered_concurrent_abort(
            prefix,
            pending,
            journal=journal,
            old_files=old_files,
            new_files=new_files,
            concurrent_modified=concurrent_modified,
            external_preserved=tuple(external_preserved),
            preserved_sources=tuple(preserved_sources),
        )
    if archived_p not in preserved_sources:
        preserved_sources.append(archived_p)


def _recover_versioned_update(
    prefix: Path,
    pending: Path,
    journal: _cfg._Journal,
    old_files: dict[str, str],
    new_files: dict[str, str],
    *,
    concurrent_abort: bool = False,
) -> str:
    old_rid = _pld._release_id_for_files(old_files)
    new_rid = _pld._release_id_for_files(new_files)
    assert new_rid is not None
    old_code_rel = _pld._code_dir_relative(old_files)
    new_code_rel = _pld._code_dir_relative(new_files)
    code_changed = old_code_rel != new_code_rel
    launcher_key = _cfg.LAUNCHER.as_posix()
    main_key = (_cfg.APP / "main.py").as_posix()
    main_changed = old_files[main_key] != new_files[main_key]
    launcher_changed = old_files[launcher_key] != new_files[launcher_key]
    archive_cands = _fs._launcher_archive_candidates(prefix, journal.backup_id)

    live_app = prefix / _cfg.APP
    saved_app = pending / _cfg.APP.name
    if not _cfg.exists(live_app) and _cfg.exists(saved_app) and _slot_version(saved_app, Path(_cfg.APP.name), old_files, new_files) in {"old", "same"}:
        live_launcher = prefix / _cfg.LAUNCHER
        saved_launcher = pending / _cfg.LAUNCHER
        live_receipt = prefix / _cfg.RECEIPT
        saved_receipt = pending / _cfg.RECEIPT.name
        _cfg.safe_parent_chain(prefix, live_app.parent)
        _cfg.safe_parent_chain(prefix, live_launcher.parent)
        _cfg.safe_parent_chain(prefix, live_receipt.parent)
        _cfg.safe_parent_chain(pending, saved_app)
        if _cfg.exists(saved_launcher):
            _cfg.safe_parent_chain(pending, saved_launcher.parent)
        if _cfg.exists(saved_receipt):
            _cfg.safe_parent_chain(pending, saved_receipt.parent)
        bin_temps = (
            *archive_cands,
            *(
                prefix / rel
                for rel in (journal.backup_launcher, journal.staged_launcher)
                if rel is not None
            ),
        )
        for bin_temp in bin_temps:
            if _cfg.exists(bin_temp):
                _cfg.safe_parent_chain(prefix, bin_temp.parent)
        concurrent_modified: set[Path] = set()
        concurrent_archives: list[tuple[Path, Path]] = []
        external_preserved: list[Path] = []
        preserved_sources: list[Path] = []
        _reconcile_preserved_source_record(
            prefix,
            pending,
            concurrent_modified,
            external_preserved,
            preserved_sources,
            expected_launcher_hash=old_files[launcher_key],
        )
        ops: list[_RecoveryOp] = [("move", saved_app, live_app)]
        staged_launcher_fallback = pending / "new" / _cfg.LAUNCHER
        staged_receipt = pending / "new" / _cfg.RECEIPT.name
        launcher_op = _plan_versioned_slot(
            kind="launcher",
            changed=launcher_changed,
            live=live_launcher,
            saved=saved_launcher,
            staged=prefix / journal.staged_launcher if journal.staged_launcher is not None else staged_launcher_fallback,
            extra_bin_temps=bin_temps,
            old_files=old_files,
            new_files=new_files,
            concurrent_modified=concurrent_modified,
            concurrent_abort=concurrent_abort,
            pending_root=pending,
            concurrent_archives=concurrent_archives,
        )
        receipt_op = _plan_versioned_slot(
            kind="receipt",
            changed=True,
            live=live_receipt,
            saved=saved_receipt,
            staged=staged_receipt,
            extra_bin_temps=(),
            old_files=old_files,
            new_files=new_files,
            concurrent_modified=concurrent_modified,
            concurrent_abort=concurrent_abort,
            pending_root=pending,
            concurrent_archives=concurrent_archives,
        )
        evacuation_slots: list[Path] = []
        if (
            launcher_op is not None
            and journal.staged_launcher is None
            and (launcher_op[0] in {"restore", "restore_edit"} or launcher_op[2] == staged_launcher_fallback)
        ):
            evacuation_slots.append(_cfg.LAUNCHER)
        if receipt_op is not None and (
            receipt_op[0] in {"restore", "restore_edit"} or receipt_op[2] == staged_receipt
        ):
            evacuation_slots.append(Path(_cfg.RECEIPT.name))
        evacuation_root = (
            _writable_evacuation_root(pending, evacuation_slots)
            if evacuation_slots
            else pending / "new"
        )
        staged_launcher_path = (
            prefix / journal.staged_launcher
            if journal.staged_launcher is not None
            else evacuation_root / _cfg.LAUNCHER
        )
        evac_receipt = evacuation_root / _cfg.RECEIPT.name
        if launcher_op is not None and launcher_op[0] == "move" and launcher_op[2] == staged_launcher_fallback:
            launcher_op = ("move", launcher_op[1], staged_launcher_path)
        if receipt_op is not None and receipt_op[0] == "move" and receipt_op[2] == staged_receipt:
            receipt_op = ("move", receipt_op[1], evac_receipt)
        if launcher_op is not None:
            ops.append(launcher_op)
        if receipt_op is not None:
            ops.append(receipt_op)
        _preflight_recovery_ops(
            prefix,
            pending,
            ops,
            staged_launcher=journal.staged_launcher,
        )
        _cln._quarantine_extra_app_entries(
            saved_app,
            old_files,
            pending / ".preserved-from-app",
            trusted_root=pending,
        )
        backup_launcher_path = prefix / journal.backup_launcher if journal.backup_launcher is not None else None
        slot_contexts = {
            live_launcher: _cfg._SlotRestoreContext(
                kind="launcher",
                saved=saved_launcher,
                staged=staged_launcher_path,
                backup_launcher=backup_launcher_path,
                archive_paths=archive_cands,
            ),
            live_receipt: _cfg._SlotRestoreContext(
                kind="receipt",
                saved=saved_receipt,
                staged=evac_receipt,
            ),
        }
        _mrk._remove_committed_marker(prefix)
        _execute_recovery_ops(
            ops,
            cleanup_root=pending,
            prefix=prefix,
            old_files=old_files,
            new_files=new_files,
            concurrent_modified=concurrent_modified,
            slot_contexts=slot_contexts,
            external_preserved=external_preserved,
            preserved_sources=preserved_sources,
        )
        for cand, rel_under_pending in concurrent_archives:
            if _cfg.exists(cand):
                _archive_concurrent_capture(
                    pending,
                    cand,
                    rel_under_pending,
                    prefix=prefix,
                    external_preserved=external_preserved,
                )
        _collect_preserved_concurrent_targets(
            prefix,
            pending,
            concurrent_modified,
            external_preserved,
            old_files=old_files,
        )
        if concurrent_modified:
            _raise_recovered_concurrent_abort(
                prefix,
                pending,
                journal=journal,
                old_files=old_files,
                new_files=new_files,
                concurrent_modified=concurrent_modified,
                external_preserved=tuple(external_preserved),
                preserved_sources=tuple(preserved_sources),
            )
        if launcher_op is None:
            _finalize_recovered_source_launcher(
                prefix,
                pending,
                saved_launcher,
                live_launcher,
                journal=journal,
                old_files=old_files,
                new_files=new_files,
                launcher_changed=launcher_changed,
                concurrent_modified=concurrent_modified,
                external_preserved=external_preserved,
                preserved_sources=preserved_sources,
            )
        if _mrk.check_installation(prefix, allow_pending=True) != old_files:
            raise _cfg.InstallError("恢复后的安装清单校验失败。")
        _cln.retire_change(
            prefix,
            pending,
            old_files=old_files,
            new_files=new_files,
            staged_launcher=journal.staged_launcher,
            backup_launcher=journal.backup_launcher,
            backup_id=journal.backup_id,
            phase="recovered",
        )
        _emit_preserved_sources(preserved_sources)
        return "restored_previous"

    live_old_code = live_app / old_code_rel
    saved_old_code = saved_app / old_code_rel
    live_new_code = live_app / new_code_rel
    live_releases = live_app / "releases"
    live_launcher = prefix / _cfg.LAUNCHER
    saved_launcher = pending / _cfg.LAUNCHER
    live_main = live_app / "main.py"
    saved_main = saved_app / "main.py"
    staged_main = pending / "new" / "app" / "main.py"
    staged_launcher_fallback = pending / "new" / _cfg.LAUNCHER
    bin_temps = (
        *archive_cands,
        *(
            prefix / rel
            for rel in (journal.backup_launcher, journal.staged_launcher)
            if rel is not None
        ),
    )
    live_receipt = prefix / _cfg.RECEIPT
    saved_receipt = pending / _cfg.RECEIPT.name
    staged_receipt = pending / "new" / _cfg.RECEIPT.name

    # Validate trusted parent chains before inspecting, quarantining, or moving anything.
    _cfg.safe_parent_chain(prefix, live_app)
    _cfg.safe_parent_chain(prefix, live_launcher.parent)
    _cfg.safe_parent_chain(prefix, live_receipt.parent)
    for live_dir in (live_releases, live_old_code, live_new_code):
        if _cfg.exists(live_dir):
            _cfg.safe_parent_chain(prefix, live_dir)
    for pending_item in (
        saved_app,
        saved_old_code,
        saved_main,
        saved_launcher,
        saved_receipt,
        pending / "new",
        pending / "new" / _cfg.APP.name,
        staged_main,
        staged_launcher_fallback,
        staged_receipt,
    ):
        if _cfg.exists(pending_item):
            _cfg.safe_parent_chain(pending, pending_item.parent)
    for bin_temp in bin_temps:
        if _cfg.exists(bin_temp):
            _cfg.safe_parent_chain(prefix, bin_temp.parent)

    restore_old_code = (
        code_changed
        and _cfg.exists(saved_old_code)
        and not _cfg.exists(live_old_code)
    )
    retaining_flat = old_rid is None and _pld._has_flat_package(new_files)
    if retaining_flat and _cfg.exists(saved_old_code) and _cfg.exists(live_old_code):
        # The original package never left the live path. Only the verified
        # snapshot in the transaction is disposable, not any added files.
        _cln._quarantine_extra_dir_entries(
            saved_old_code,
            {Path(path).name for path in old_files if _pld._legacy_package_re().fullmatch(path)},
            pending / ".preserved-from-app", old_code_rel, trusted_root=pending,
        )
    elif code_changed and _cfg.exists(saved_old_code) and _cfg.exists(live_old_code):
        preserve_root = pending / ".preserved-from-app"
        _cfg.safe_parent_chain(pending, preserve_root)
        preserve_root.mkdir(mode=0o700, exist_ok=True)
        preserved_code = preserve_root / old_code_rel
        if preserved_code.parent != preserve_root:
            _cfg.safe_parent_chain(preserve_root, preserved_code.parent)
            preserved_code.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if _cfg.exists(preserved_code):
            preserved_code = preserved_code.with_name(
                f"{preserved_code.name}-{uuid.uuid4().hex}"
            )
        _fs.rename_exclusive(saved_old_code, preserved_code)
    evacuate_new_code = code_changed and _cfg.exists(live_new_code)
    remove_releases_dir = code_changed and old_rid is None and _cfg.exists(live_releases)

    concurrent_modified = set()
    concurrent_archives = []
    external_preserved = []
    preserved_sources = []
    _reconcile_preserved_source_record(
        prefix,
        pending,
        concurrent_modified,
        external_preserved,
        preserved_sources,
        expected_launcher_hash=old_files[launcher_key],
    )
    main_op = _plan_versioned_slot(
        kind="main",
        changed=main_changed,
        live=live_main,
        saved=saved_main,
        staged=staged_main,
        extra_bin_temps=(),
        old_files=old_files,
        new_files=new_files,
        concurrent_modified=concurrent_modified,
        concurrent_abort=concurrent_abort,
        pending_root=pending,
        concurrent_archives=concurrent_archives,
    )
    launcher_op = _plan_versioned_slot(
        kind="launcher",
        changed=launcher_changed,
        live=live_launcher,
        saved=saved_launcher,
        staged=(
            prefix / journal.staged_launcher
            if journal.staged_launcher is not None
            else staged_launcher_fallback
        ),
        extra_bin_temps=bin_temps,
        old_files=old_files,
        new_files=new_files,
        concurrent_modified=concurrent_modified,
        concurrent_abort=concurrent_abort,
        pending_root=pending,
        concurrent_archives=concurrent_archives,
    )
    receipt_op = _plan_versioned_slot(
        kind="receipt",
        changed=True,
        live=live_receipt,
        saved=saved_receipt,
        staged=staged_receipt,
        extra_bin_temps=(),
        old_files=old_files,
        new_files=new_files,
        concurrent_modified=concurrent_modified,
        concurrent_abort=concurrent_abort,
        pending_root=pending,
        concurrent_archives=concurrent_archives,
    )

    evacuation_slots = []
    if evacuate_new_code:
        evacuation_slots.append(Path(_cfg.APP.name) / new_code_rel)
    if main_op is not None and (main_op[0] in {"restore", "restore_edit"} or main_op[2] == staged_main):
        evacuation_slots.append(Path(_cfg.APP.name) / "main.py")
    if (
        launcher_op is not None
        and journal.staged_launcher is None
        and (launcher_op[0] in {"restore", "restore_edit"} or launcher_op[2] == staged_launcher_fallback)
    ):
        evacuation_slots.append(_cfg.LAUNCHER)
    if receipt_op is not None and (receipt_op[0] in {"restore", "restore_edit"} or receipt_op[2] == staged_receipt):
        evacuation_slots.append(Path(_cfg.RECEIPT.name))
    evacuation_root = (
        _writable_evacuation_root(pending, evacuation_slots)
        if evacuation_slots
        else pending / "new"
    )
    evac_main = evacuation_root / _cfg.APP.name / "main.py"
    staged_launcher_path = (
        prefix / journal.staged_launcher
        if journal.staged_launcher is not None
        else evacuation_root / _cfg.LAUNCHER
    )
    evac_receipt = evacuation_root / _cfg.RECEIPT.name
    if main_op is not None and main_op[0] == "move" and main_op[2] == staged_main:
        main_op = ("move", main_op[1], evac_main)
    if launcher_op is not None and launcher_op[0] == "move" and launcher_op[2] == staged_launcher_fallback:
        launcher_op = ("move", launcher_op[1], staged_launcher_path)
    if receipt_op is not None and receipt_op[0] == "move" and receipt_op[2] == staged_receipt:
        receipt_op = ("move", receipt_op[1], evac_receipt)

    # Restore app/main.py BEFORE bin/ launcher so an older interpreter never invokes a newer trampoline.
    ops = []
    if restore_old_code:
        ops.append(("move", saved_old_code, live_old_code))
    if main_op is not None:
        ops.append(main_op)
    if launcher_op is not None:
        ops.append(launcher_op)
    # A process that already read the dispatcher must see the restored
    # receipt before the last release disappears.
    if retaining_flat and receipt_op is not None:
        ops.append(receipt_op)
    if evacuate_new_code:
        ops.append(("move", live_new_code, evacuation_root / _cfg.APP.name / new_code_rel))
    if remove_releases_dir:
        ops.append(("rmdir_empty", live_releases, live_releases))
    if not retaining_flat and receipt_op is not None:
        ops.append(receipt_op)

    _preflight_recovery_ops(
        prefix,
        pending,
        ops,
        staged_launcher=journal.staged_launcher,
    )

    allowed_live_app = {"main.py", "releases"}
    if _pld._has_flat_package(old_files):
        allowed_live_app.add("daily_fortune")
    _cln._quarantine_extra_dir_entries(
        live_app,
        allowed_live_app,
        pending / ".preserved-from-live-app",
        Path(),
        trusted_root=prefix,
    )
    if _cfg.exists(live_releases):
        keep_release_names: set[str] = set()
        if old_rid is not None:
            keep_release_names.add(old_rid)
        if evacuate_new_code:
            keep_release_names.add(new_rid)
        _cln._quarantine_extra_releases_entries(
            live_releases,
            keep_release_names,
            pending / ".preserved-from-live-app",
            trusted_root=prefix,
        )

    if restore_old_code:
        _cln._quarantine_extra_code_entries(
            saved_old_code,
            old_code_rel,
            old_files,
            pending / ".preserved-from-app",
            trusted_root=pending,
        )
    elif _cfg.exists(live_old_code):
        _cln._quarantine_extra_code_entries(
            live_old_code,
            old_code_rel,
            old_files,
            pending / ".preserved-from-app",
            trusted_root=prefix,
            allow_modified_out=concurrent_modified if concurrent_abort else None,
        )
    if old_rid is not None and _pld._has_flat_package(old_files):
        _cln._quarantine_extra_code_entries(
            live_app / "daily_fortune", Path("daily_fortune"), old_files,
            pending / ".preserved-from-app", trusted_root=prefix,
            allow_modified_out=concurrent_modified if concurrent_abort else None,
        )
    if evacuate_new_code:
        _cln._quarantine_extra_code_entries(
            live_new_code,
            new_code_rel,
            new_files,
            pending / ".preserved-from-live-app",
            trusted_root=prefix,
        )

    _mrk._remove_committed_marker(prefix)
    backup_launcher_path = prefix / journal.backup_launcher if journal.backup_launcher is not None else None
    slot_contexts = {
        live_main: _cfg._SlotRestoreContext(
            kind="main",
            saved=saved_main,
            staged=evac_main,
        ),
        live_launcher: _cfg._SlotRestoreContext(
            kind="launcher",
            saved=saved_launcher,
            staged=staged_launcher_path,
            backup_launcher=backup_launcher_path,
            archive_paths=archive_cands,
        ),
        live_receipt: _cfg._SlotRestoreContext(
            kind="receipt",
            saved=saved_receipt,
            staged=evac_receipt,
        ),
    }
    _execute_recovery_ops(
        ops,
        cleanup_root=pending,
        prefix=prefix,
        old_files=old_files,
        new_files=new_files,
        concurrent_modified=concurrent_modified,
        slot_contexts=slot_contexts,
        external_preserved=external_preserved,
        preserved_sources=preserved_sources,
    )
    for cand, rel_under_pending in concurrent_archives:
        if _cfg.exists(cand):
            _archive_concurrent_capture(
                pending,
                cand,
                rel_under_pending,
                prefix=prefix,
                external_preserved=external_preserved,
            )
    _collect_preserved_concurrent_targets(
        prefix,
        pending,
        concurrent_modified,
        external_preserved,
        old_files=old_files,
    )
    if concurrent_modified:
        if code_changed and (_cfg.exists(live_new_code) or (old_rid is None and _cfg.exists(live_releases))):
            raise _cfg.InstallError("恢复后仍有未撤回的新版本目录。")
        for relative, expected_hash in old_files.items():
            path = prefix / relative
            if path in concurrent_modified:
                if not _cfg.regular(path):
                    raise _cfg.InstallError("受管文件不是普通文件，已停止：{}".format(path))
                continue
            _pld.check_file(path, expected_hash)
        if live_receipt not in concurrent_modified and _pld.read_receipt(live_receipt) != old_files:
            raise _cfg.InstallError("安装清单在操作期间发生变化：{}".format(live_receipt))
        _raise_recovered_concurrent_abort(
            prefix,
            pending,
            journal=journal,
            old_files=old_files,
            new_files=new_files,
            concurrent_modified=concurrent_modified,
            external_preserved=tuple(external_preserved),
            preserved_sources=tuple(preserved_sources),
        )
    if launcher_op is None:
        _finalize_recovered_source_launcher(
            prefix,
            pending,
            saved_launcher,
            live_launcher,
            journal=journal,
            old_files=old_files,
            new_files=new_files,
            launcher_changed=launcher_changed,
            concurrent_modified=concurrent_modified,
            external_preserved=external_preserved,
            preserved_sources=preserved_sources,
        )
    if _mrk.check_installation(prefix, allow_pending=True) != old_files:
        raise _cfg.InstallError("恢复后的安装清单校验失败。")
    _cln.retire_change(
        prefix,
        pending,
        old_files=old_files,
        new_files=new_files,
        staged_launcher=journal.staged_launcher,
        backup_launcher=journal.backup_launcher,
        backup_id=journal.backup_id,
        phase="recovered",
    )
    _emit_preserved_sources(preserved_sources)
    return "restored_previous"


def recover_change(prefix, *, concurrent_abort: bool = False) -> Optional[str]:
    pending = prefix / _cfg.BASE / _cfg.TRANSACTION
    if not _cfg.exists(pending):
        return None
    _cfg.safe_parent_chain(prefix, pending)
    try:
        journal = _pld._parse_journal(pending)
    except _cfg.InstallError as error:
        raise _cfg._DamagedInstallation(str(error)) from error
    old_files = journal.old_files
    new_files = journal.new_files
    if old_files is not None and new_files is not None and _pld._release_id_for_files(new_files) is not None:
        return _recover_versioned_update(
            prefix,
            pending,
            journal,
            old_files,
            new_files,
            concurrent_abort=concurrent_abort,
        )
    paths = _cln.change_paths(prefix, old_files, new_files)
    if old_files is None:
        assert new_files is not None
        live_slots = [(live, slot) for live, slot in reversed(paths) if _cfg.exists(live)]
        need_pending_new = any(
            slot != _cfg.LAUNCHER or journal.staged_launcher is None for _, slot in live_slots
        )
        evacuation_root = (
            _writable_evacuation_root(
                pending,
                [
                    slot
                    for _, slot in live_slots
                    if slot != _cfg.LAUNCHER or journal.staged_launcher is None
                ],
            )
            if need_pending_new
            else pending / "new"
        )
        live_conflicts = [
            (
                live,
                slot,
                prefix / journal.staged_launcher
                if slot == _cfg.LAUNCHER and journal.staged_launcher is not None
                else evacuation_root / slot,
            )
            for live, slot in live_slots
        ]
        moves = [(live, staged) for live, _, staged in live_conflicts]
        _preflight_recovery_moves(prefix, pending, moves)
        for live, slot, _ in live_conflicts:
            _cln._validate_slot(
                live,
                slot,
                new_files,
                pending / ".preserved-from-live-app",
                trusted_root=prefix,
            )
        _mrk._remove_committed_marker(prefix)
        _execute_recovery_moves(moves, cleanup_root=pending)
        for live, _ in paths:
            if _cfg.exists(live):
                raise _cfg.InstallError("恢复后的安装残留未能清理：{}".format(live))
        _cln.retire_change(
            prefix,
            pending,
            old_files=None,
            new_files=new_files,
            staged_launcher=journal.staged_launcher,
            backup_launcher=journal.backup_launcher,
            phase="recovered",
        )
        return "reverted_install"

    slot_actions: list[tuple[str, Path, Path]] = []
    evacuation_slots: list[Path] = []
    evac_sources: dict[Path, Path] = {}
    evac_refills: dict[Path, Path] = {}

    for live, slot in reversed(paths):
        if new_files is None and slot == _cfg.LAUNCHER and journal.staged_launcher is not None:
            saved_path = prefix / journal.staged_launcher
        else:
            saved_path = pending / slot
        if _cfg.exists(saved_path):
            if not _cfg.exists(live):
                slot_actions.append(("S1", live, slot))
            elif new_files is None:
                raise _cfg.InstallError("恢复目标已有文件，已保留备份：{}".format(live))
            else:
                live_ver = _slot_version(live, slot, old_files, new_files)
                saved_ver = _slot_version(saved_path, slot, old_files, new_files)
                if live_ver in {"old", "same"} and saved_ver == "new":
                    slot_actions.append(("S3-half", live, slot))
                    evacuation_slots.append(slot)
                elif live_ver in {"old", "same"} and saved_ver in {"old", "same"}:
                    slot_actions.append(("S3-dup-old", live, slot))
                else:
                    slot_actions.append(("S3", live, slot))
                    evacuation_slots.append(slot)
        elif new_files is not None and _cfg.exists(live):
            staged_path = pending / "new" / slot
            try:
                staged_exists = _cfg.exists(staged_path)
            except PermissionError:
                staged_exists = False
            if staged_exists:
                live_ver = _slot_version(live, slot, old_files, new_files)
                staged_ver = _slot_version(staged_path, slot, old_files, new_files)
                if staged_ver == "old" and live_ver not in {"old", "same"}:
                    slot_actions.append(("S2", live, slot))
        elif new_files is not None and not _cfg.exists(live) and slot == Path(_cfg.APP.name):
            candidates: list[Path] = []
            staged_path = pending / "new" / slot
            if _cfg.exists(staged_path):
                candidates.append(staged_path)
            for entry in sorted(pending.iterdir()):
                if _cfg.EVACUATE_APP_NAME.fullmatch(entry.name):
                    info = entry.lstat()
                    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not _cfg.reparse_point(info):
                        candidates.append(entry)
            old_matches = [
                cand for cand in candidates
                if _slot_version(cand, slot, old_files, new_files) in {"old", "same"}
            ]
            if len(old_matches) == 1:
                chosen_old = old_matches[0]
                slot_actions.append(("S1-evac", live, slot))
                evac_sources[slot] = chosen_old
                if chosen_old == staged_path:
                    new_evac = [
                        cand for cand in candidates
                        if cand != chosen_old
                        and _cfg.EVACUATE_APP_NAME.fullmatch(cand.name)
                        and _slot_version(cand, slot, old_files, new_files) == "new"
                    ]
                    if len(new_evac) == 1:
                        evac_refills[slot] = new_evac[0]

    evacuation_root = (
        _writable_evacuation_root(pending, evacuation_slots)
        if evacuation_slots
        else pending / "new"
    )

    def build_ops(*, swap_enabled: bool) -> list[_RecoveryOp]:
        ops: list[_RecoveryOp] = []
        for state, live, slot in slot_actions:
            if new_files is None and slot == _cfg.LAUNCHER and journal.staged_launcher is not None:
                saved_path = prefix / journal.staged_launcher
            else:
                saved_path = pending / slot
            staged_path = pending / "new" / slot
            evac_target = evacuation_root / slot
            if state == "S1":
                ops.append(("move", saved_path, live))
            elif state == "S1-evac":
                old_src = evac_sources[slot]
                ops.append(("move", old_src, live))
                refill = evac_refills.get(slot)
                if refill is not None:
                    ops.append(("move", refill, staged_path))
            elif state == "S3-dup-old":
                continue
            elif state == "S3-half":
                ops.append(("move", saved_path, evac_target))
            elif state == "S3":
                if swap_enabled:
                    ops.append(("swap", saved_path, live))
                    ops.append(("move", saved_path, evac_target))
                else:
                    ops.append(("move", live, evac_target))
                    ops.append(("move", saved_path, live))
            elif state == "S2":
                if swap_enabled:
                    ops.append(("swap", staged_path, live))
                else:
                    ops.append(("move", staged_path, saved_path))
                    ops.append(("move", live, staged_path))
                    ops.append(("move", saved_path, live))
        return ops

    use_swap = new_files is not None and _fs._supports_rename_swap()
    ops = build_ops(swap_enabled=use_swap)
    _preflight_recovery_ops(prefix, pending, ops, staged_launcher=journal.staged_launcher)
    for state, live, slot in slot_actions:
        if new_files is None and slot == _cfg.LAUNCHER and journal.staged_launcher is not None:
            saved_path = prefix / journal.staged_launcher
            saved_root = prefix
        else:
            saved_path = pending / slot
            saved_root = pending
        staged_path = pending / "new" / slot
        if state == "S1":
            _cln._validate_slot(saved_path, slot, old_files, pending / ".preserved-from-app", trusted_root=saved_root)
        elif state == "S1-evac":
            _cln._validate_slot(evac_sources[slot], slot, old_files, pending / ".preserved-from-app", trusted_root=pending)
            refill = evac_refills.get(slot)
            if refill is not None:
                assert new_files is not None
                _cln._validate_slot(refill, slot, new_files, pending / ".preserved-from-live-app", trusted_root=pending)
        elif state == "S3-dup-old":
            _cln._validate_slot(live, slot, old_files, pending / ".preserved-from-live-app", trusted_root=prefix)
            _cln._validate_slot(saved_path, slot, old_files, pending / ".preserved-from-app", trusted_root=saved_root)
        elif state == "S3-half":
            assert new_files is not None
            _cln._validate_slot(saved_path, slot, new_files, pending / ".preserved-from-live-app", trusted_root=saved_root)
        elif state == "S3":
            assert new_files is not None
            _cln._validate_slot(saved_path, slot, old_files, pending / ".preserved-from-app", trusted_root=saved_root)
            _cln._validate_slot(live, slot, new_files, pending / ".preserved-from-live-app", trusted_root=prefix)
        elif state == "S2":
            assert new_files is not None
            _cln._validate_slot(staged_path, slot, old_files, pending / ".preserved-from-app", trusted_root=pending)
            _cln._validate_slot(live, slot, new_files, pending / ".preserved-from-live-app", trusted_root=prefix)
    _mrk._remove_committed_marker(prefix)
    legacy_concurrent: set[Path] = set()
    legacy_external: list[Path] = []
    legacy_preserved: list[Path] = []
    _reconcile_preserved_source_record(
        prefix,
        pending,
        legacy_concurrent,
        legacy_external,
        legacy_preserved,
        expected_launcher_hash=old_files[_cfg.LAUNCHER.as_posix()],
    )
    _collect_preserved_concurrent_targets(
        prefix,
        pending,
        legacy_concurrent,
        legacy_external,
        old_files=old_files,
    )
    if legacy_concurrent:
        assert new_files is not None
        _raise_recovered_concurrent_abort(
            prefix,
            pending,
            journal=journal,
            old_files=old_files,
            new_files=new_files,
            concurrent_modified=legacy_concurrent,
            external_preserved=tuple(legacy_external),
            preserved_sources=tuple(legacy_preserved),
        )
    try:
        _execute_recovery_ops(
            ops,
            cleanup_root=pending,
            prefix=prefix,
            concurrent_modified=legacy_concurrent,
            external_preserved=legacy_external,
            preserved_sources=legacy_preserved,
        )
    except OSError as error:
        if not use_swap or error.errno not in _fs._RENAME_SWAP_UNSUPPORTED_ERRNOS:
            raise
        fallback_ops = build_ops(swap_enabled=False)
        _preflight_recovery_ops(prefix, pending, fallback_ops, staged_launcher=journal.staged_launcher)
        _execute_recovery_ops(
            fallback_ops,
            cleanup_root=pending,
            prefix=prefix,
            concurrent_modified=legacy_concurrent,
            external_preserved=legacy_external,
            preserved_sources=legacy_preserved,
        )
    if _mrk.check_installation(prefix, allow_pending=True) != old_files:
        raise _cfg.InstallError("恢复后的安装清单校验失败。")
    _cln.retire_change(
        prefix,
        pending,
        old_files=old_files,
        new_files=new_files,
        staged_launcher=journal.staged_launcher,
        backup_launcher=journal.backup_launcher,
        backup_id=journal.backup_id,
        phase="recovered",
    )
    _emit_preserved_sources(legacy_preserved)
    return "restored_previous"


def _verify_committed_install(prefix: Path, expected: dict[str, str]) -> None:
    if _mrk.check_installation(prefix, allow_markers=True) != expected:
        raise _cfg.InstallError("上次安装已提交，但当前安装清单与预期版本不一致，请检查或修复后重试。")
    _pld.verify_command([str(prefix / _cfg.LAUNCHER), "--version"])
