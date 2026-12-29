#!/usr/bin/env python3
"""Install, update, and remove the offline CLI using verified receipts."""
import sys

if sys.version_info < (3, 11):
    print("需要 Python 3.11 或更新版本：https://www.python.org/downloads/", file=sys.stderr)
    sys.exit(1)

import argparse
from contextlib import contextmanager, suppress
import ctypes as ctypes
import errno
import io
import json
import os
from pathlib import Path
import shlex
import shutil as shutil
import typing
from typing import Any, Optional
import uuid
if sys.platform == "win32":
    import msvcrt as msvcrt
else:
    import fcntl as fcntl
import types

def _bootstrap_package_imports() -> None:
    script_dir = Path(__file__).resolve().parent
    repo_root = str(script_dir.parent)
    if not sys.path or sys.path[0] != repo_root:
        sys.path.insert(0, repo_root)
    if __name__ == "__main__":
        existing = sys.modules.get("scripts")
        if existing is not None:
            existing_file = getattr(existing, "__file__", None)
            if existing_file is None or Path(existing_file).resolve().parent != script_dir:
                for name in [key for key in sys.modules if key == "scripts" or key.startswith("scripts.")]:
                    del sys.modules[name]


_bootstrap_package_imports()

from scripts.installer import config as _cfg  # noqa: E402
from scripts.installer import fs_ops as _fs  # noqa: E402
from scripts.installer import payloads as _pld  # noqa: E402
from scripts.installer import markers as _mrk  # noqa: E402
from scripts.installer import unlink_safe as _ulk  # noqa: E402
from scripts.installer import conflicts as _cnf  # noqa: E402
from scripts.installer import cleanup as _cln  # noqa: E402
from scripts.installer import recovery as _rec  # noqa: E402

_SUBMODULES = (_cfg, _fs, _pld, _mrk, _ulk, _cnf, _cln, _rec)
_TYPING_EXPORTS = frozenset(typing.__all__)
_OWNERS: dict[str, types.ModuleType] = {}


def _register_submodule_exports() -> None:
    ns = globals()
    for mod in _SUBMODULES:
        for name, val in vars(mod).items():
            if name.startswith("__") or isinstance(val, types.ModuleType) or name in _TYPING_EXPORTS:
                continue
            if isinstance(val, type) or callable(val):
                if getattr(val, "__module__", None) != mod.__name__:
                    continue
            if name in ns:
                continue
            _OWNERS[name] = mod
            ns[name] = val


_register_submodule_exports()


def __getattr__(name: str) -> Any:
    owner = _OWNERS.get(name)
    if owner is not None:
        return getattr(owner, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _InstallerFacade(types.ModuleType):
    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        owner = _OWNERS.get(name)
        if owner is not None:
            setattr(owner, name, value)
        if name == "__file__":
            _cfg.SOURCE_FILE = str(value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        owner = _OWNERS.get(name)
        if owner is not None:
            delattr(owner, name)


sys.modules[__name__].__class__ = _InstallerFacade

def install(prefix):
    _mrk.check_install_target(prefix)
    payloads = _pld.application_payloads()
    launcher_content = _pld.launcher_bytes(prefix)
    new_files = {relative: _cfg.digest(content) for relative, content in payloads.items()}
    new_files[_cfg.LAUNCHER.as_posix()] = _cfg.digest(launcher_content)
    staged_launcher_rel = (_cfg.LAUNCHER.parent / (_cfg.STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
    made_dirs: list[Path] = []
    try:
        _cfg.make_dir(prefix, prefix / "bin", made_dirs)
        _cfg.make_dir(prefix, prefix / _cfg.BASE, made_dirs)
        _cfg.make_dir(prefix, prefix / _cfg.STATE, made_dirs, mode=0o700)
        with _cln.prepare_change(
            prefix,
            old_files=None,
            new_files=new_files,
            staged_launcher=staged_launcher_rel,
        ) as draft:
            stage = draft / "new"
            for relative, content in payloads.items():
                target = stage / Path(relative).relative_to(_cfg.BASE)
                target.parent.mkdir(parents=True, exist_ok=True)
                _cfg.write_new(target, content, 0o644)
            _cfg.write_new(stage / _cfg.RECEIPT.name, _pld.receipt_bytes(new_files), 0o600)
            # Keep the initial launcher on bin/'s own filesystem so publishing it never hits EXDEV.
            _cfg.write_new(prefix / staged_launcher_rel, launcher_content, 0o755)
            version = _pld.verify_application(stage / "app")
            apply_change(
                prefix,
                draft,
                old_files=None,
                new_files=new_files,
                version=version,
                staged_launcher=staged_launcher_rel,
            )
    except (OSError, _cfg.InstallError, KeyboardInterrupt):
        for path in reversed(made_dirs):
            with suppress(OSError):
                path.rmdir()
        raise
    _pld._print_install_complete(prefix)
    _mrk._remove_committed_marker(prefix)


def uninstall(prefix):
    files = _mrk.check_installation(prefix, removing=True)
    staged_launcher_rel = (_cfg.LAUNCHER.parent / (_cfg.STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
    with _cln.prepare_change(
        prefix,
        old_files=files,
        new_files=None,
        staged_launcher=staged_launcher_rel,
    ) as draft:
        apply_change(
            prefix,
            draft,
            files,
            new_files=None,
            staged_launcher=staged_launcher_rel,
        )
    _pld._print_uninstall_complete(prefix)
    _mrk._remove_committed_marker(prefix)


def apply_change(
    prefix,
    draft,
    old_files: Optional[dict[str, str]],
    new_files: Optional[dict[str, str]],
    version=None,
    *,
    staged_launcher: Optional[str] = None,
    backup_launcher: Optional[str] = None,
    backup_id: Optional[str] = None,
):
    installing = old_files is None
    updating = old_files is not None and new_files is not None
    uninstalling = new_files is None
    if installing and uninstalling:
        raise _cfg.InstallError("安装变更缺少有效的版本清单。")
    paths = _cln.change_paths(prefix, old_files, new_files)
    versioned_update = updating and new_files is not None and _pld._release_id_for_files(new_files) is not None
    if old_files is not None:
        if _mrk.check_installation(prefix, removing=uninstalling, allow_staging=True) != old_files:
            raise _cfg.InstallError("安装内容在验证期间发生变化，请重试。")
        if versioned_update:
            assert new_files is not None
            old_code_rel = _pld._code_dir_relative(old_files)
            new_code_rel = _pld._code_dir_relative(new_files)
            code_changed = old_code_rel != new_code_rel
            main_key = (_cfg.APP / "main.py").as_posix()
            launcher_key = _cfg.LAUNCHER.as_posix()
            main_changed = old_files[main_key] != new_files[main_key]
            launcher_changed = old_files[launcher_key] != new_files[launcher_key]
            if not code_changed:
                old_code_prefix = _cfg.APP / old_code_rel
                old_code_files = {
                    k: v for k, v in old_files.items() if Path(k).is_relative_to(old_code_prefix)
                }
                new_code_files = {
                    k: v for k, v in new_files.items() if Path(k).is_relative_to(old_code_prefix)
                }
                if old_code_files != new_code_files:
                    raise _cfg.InstallError("相同版本目录的清单内容不一致。")
            if code_changed:
                (draft / "app" / old_code_rel).parent.mkdir(parents=True, exist_ok=True)
            if main_changed:
                (draft / "app").mkdir(parents=True, exist_ok=True)
            if launcher_changed:
                (draft / _cfg.LAUNCHER).parent.mkdir(parents=True, exist_ok=True)
        else:
            for _, slot in paths:
                (draft / slot).parent.mkdir(parents=True, exist_ok=True)
    else:
        for live, _ in paths:
            _cfg.safe_parent_chain(prefix, live.parent)
            if _cfg.exists(live):
                raise _cfg.InstallError("安装目标已存在，请重试：{}".format(live))
    if staged_launcher is not None:
        staged_launcher_path = prefix / staged_launcher
        _cfg.safe_parent_chain(prefix, staged_launcher_path.parent)
        if new_files is not None:
            _pld.check_file(staged_launcher_path, new_files[_cfg.LAUNCHER.as_posix()])
        elif _cfg.exists(staged_launcher_path):
            raise _cfg.InstallError("启动器暂存路径已存在：{}".format(staged_launcher_path))
    if backup_launcher is not None:
        backup_launcher_path = prefix / backup_launcher
        _cfg.safe_parent_chain(prefix, backup_launcher_path.parent)
        if _cfg.exists(backup_launcher_path):
            raise _cfg.InstallError("启动器备份暂存路径已存在：{}".format(backup_launcher_path))
    journal_obj = _cfg._Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )
    journal_data = journal_obj.to_dict()
    journal_path = draft / _cfg.JOURNAL
    if _cfg.exists(journal_path):
        info = journal_path.lstat()
        if not _cfg._is_plain_reg(info):
            raise _cfg.InstallError("暂存恢复记录不是普通文件：{}".format(journal_path))
        if _cfg.read_json(journal_path, "安装恢复记录") != journal_data:
            raise _cfg.InstallError("暂存恢复记录与安装清单不一致，请重试。")
    else:
        _cfg.write_new(journal_path, json.dumps(journal_data, ensure_ascii=False).encode("utf-8"), 0o600, sync=True)
    pending = prefix / _cfg.BASE / _cfg.TRANSACTION
    _fs.rename_exclusive(draft, pending)

    def staged_source_for(slot: Path) -> Path:
        if staged_launcher is not None and slot == _cfg.LAUNCHER:
            return prefix / staged_launcher
        return pending / "new" / slot

    try:
        if versioned_update:
            assert old_files is not None and new_files is not None
            old_code_rel = _pld._code_dir_relative(old_files)
            new_code_rel = _pld._code_dir_relative(new_files)
            code_changed = old_code_rel != new_code_rel
            launcher_key = _cfg.LAUNCHER.as_posix()
            main_key = (_cfg.APP / "main.py").as_posix()
            main_changed = old_files[main_key] != new_files[main_key]
            launcher_changed = old_files[launcher_key] != new_files[launcher_key]
            if code_changed:
                live_releases = prefix / _cfg.APP / "releases"
                _cfg.safe_parent_chain(prefix, live_releases)
                if not _cfg.exists(live_releases):
                    live_releases.mkdir(mode=0o755)
                _fs.rename_exclusive(pending / "new/app" / new_code_rel, prefix / _cfg.APP / new_code_rel)
            # Switch launcher BEFORE app/main.py so a compatible Python 3.11+ interpreter handles both generations.
            if launcher_changed:
                _rec._switch_versioned_file(
                    prefix,
                    pending,
                    kind="launcher",
                    staged_source=staged_source_for(_cfg.LAUNCHER),
                    live=prefix / _cfg.LAUNCHER,
                    saved_dest=pending / _cfg.LAUNCHER,
                    old_files=old_files,
                    new_files=new_files,
                    backup_id=backup_id,
                )
            if main_changed:
                _rec._switch_versioned_file(
                    prefix,
                    pending,
                    kind="main",
                    staged_source=pending / "new/app/main.py",
                    live=prefix / _cfg.APP / "main.py",
                    saved_dest=pending / "app/main.py",
                    old_files=old_files,
                    new_files=new_files,
                )
            if code_changed:
                live_old_dir = prefix / _cfg.APP / old_code_rel
                retired_old_dir = pending / "app" / old_code_rel
                # Legacy interpreters can still import modules by their original
                # names long after the dispatcher has taken over.
                retire_source = (
                    pending / "new/app" / old_code_rel
                    if old_code_rel == Path("daily_fortune") and _pld._has_flat_package(new_files) else live_old_dir
                )
                _fs.rename_exclusive(retire_source, retired_old_dir)
                if not _rec._code_dir_matches_files(retired_old_dir, old_code_rel, old_files):
                    _fs.rename_exclusive(retired_old_dir, retire_source)
                    raise _cfg._ConcurrentModificationError(
                        "受管程序目录在更新期间被外部修改，已中止更新并保留修改：{}".format(live_old_dir)
                    )
            _rec._switch_versioned_file(
                prefix,
                pending,
                kind="receipt",
                staged_source=pending / "new" / _cfg.RECEIPT.name,
                live=prefix / _cfg.RECEIPT,
                saved_dest=pending / _cfg.RECEIPT.name,
                old_files=old_files,
                new_files=new_files,
            )
        elif updating and _fs._supports_rename_swap():
            fallback_start = len(paths)
            for index, (live, slot) in enumerate(paths):
                source = staged_source_for(slot)
                try:
                    _fs.rename_swap(source, live)
                except OSError as error:
                    if error.errno in _fs._RENAME_SWAP_UNSUPPORTED_ERRNOS:
                        fallback_start = index
                        break
                    raise
                _fs.rename_exclusive(source, pending / slot)
                _cln.check_slot(pending / slot, slot, old_files)
            remaining = paths[fallback_start:]
            if remaining:
                for live, slot in remaining:
                    _fs.rename_exclusive(live, pending / slot)
                    _cln.check_slot(pending / slot, slot, old_files)
                for live, slot in remaining:
                    _fs.rename_exclusive(staged_source_for(slot), live)
        else:
            if old_files is not None:
                for live, slot in paths:
                    if uninstalling and slot == _cfg.LAUNCHER and staged_launcher is not None:
                        dest = prefix / staged_launcher
                        _cfg.safe_parent_chain(prefix, dest.parent)
                    else:
                        dest = pending / slot
                    _fs.rename_exclusive(live, dest)
                    _cln.check_slot(dest, slot, old_files)
            if new_files is not None:
                for live, slot in paths:
                    _fs.rename_exclusive(staged_source_for(slot), live)
        if new_files is not None:
            if _mrk.check_installation(prefix, allow_pending=True) != new_files:
                raise _cfg.InstallError("新安装的清单校验失败。")
            if _pld.verify_command([str(prefix / _cfg.LAUNCHER), "--version"]) != version:
                raise _cfg.InstallError("启动器未返回暂存版本。")
        phase = "installed" if installing else "uninstalled" if uninstalling else None
        return _cln.retire_change(
            prefix,
            pending,
            keep_backup=updating,
            old_files=old_files,
            new_files=new_files,
            staged_launcher=staged_launcher,
            backup_launcher=backup_launcher,
            backup_id=backup_id,
            phase=phase,
        )
    except (OSError, _cfg.InstallError, KeyboardInterrupt) as error:
        if not _cfg.exists(pending):
            raise
        concurrent_abort = isinstance(error, _cfg._ConcurrentModificationError)
        try:
            _rec.recover_change(prefix, concurrent_abort=concurrent_abort)
        except _cfg._ConcurrentModificationError as post_error:
            if not isinstance(error, _cfg._ConcurrentModificationError):
                raise _cfg.InstallError("{}（触发回滚的原因为：{}）".format(post_error, _cfg._error_text(error))) from error
            raise _cfg.InstallError(str(post_error)) from error
        except (OSError, _cfg.InstallError, KeyboardInterrupt) as rollback_error:
            raise _cfg.InstallError("安装变更中断，恢复失败：{}。请检查恢复目录：{}".format(
                _cfg._error_text(rollback_error), pending)) from error
        outcome = "已撤销未完成的安装" if installing else "已恢复原版本"
        if isinstance(error, KeyboardInterrupt):
            print("{}。".format(outcome), file=sys.stderr)
            raise
        raise _cfg.InstallError("{}。{}。".format(_cfg._error_text(error), outcome)) from error


def update(prefix):
    if sys.platform not in {"darwin", "win32"}:
        raise _cfg.InstallError("保留备份的原地更新目前支持 macOS 和 Windows。")
    base = prefix / _cfg.BASE
    launcher = prefix / _cfg.LAUNCHER
    old_files = _mrk.check_installation(prefix)
    payloads = _pld.application_payloads()
    new_files = {relative: _cfg.digest(content) for relative, content in payloads.items()}
    # A flat process predating this installer has no lease or snapshot. Keep
    # exactly its original package under receipt control until uninstall.
    flat_re = _pld._legacy_package_re()
    flat_files = {k: v for k, v in old_files.items() if flat_re.fullmatch(k)}
    new_files.update(flat_files)
    launcher_key = _cfg.LAUNCHER.as_posix()
    launcher_hash = old_files[launcher_key]
    replacement = None
    candidate = _pld.launcher_bytes(prefix)
    if _cfg.digest(candidate) != launcher_hash:
        replacement = candidate
    if replacement is None:
        _pld.verify_command([str(launcher), "--version"])
    else:
        launcher_hash = _cfg.digest(replacement)
    new_files[launcher_key] = launcher_hash
    if new_files == old_files:
        print("已安装的程序与当前源码一致。")
        return
    if not os.access(base, os.W_OK | os.X_OK):
        raise _cfg.InstallError("更新所需目录缺少写入、执行权限：{}".format(base))

    staged_launcher_rel: Optional[str] = None
    backup_launcher_rel: Optional[str] = None
    backup_id = uuid.uuid4().hex
    if replacement is not None:
        staged_launcher_rel = (_cfg.LAUNCHER.parent / (_cfg.STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
        backup_launcher_rel = (_cfg.LAUNCHER.parent / (_cfg.STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
    with _cln.prepare_change(
        prefix,
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher_rel,
        backup_launcher=backup_launcher_rel,
        backup_id=backup_id,
    ) as draft:
        stage = draft / "new"
        for relative, content in payloads.items():
            target = stage / Path(relative).relative_to(_cfg.BASE)
            target.parent.mkdir(parents=True, exist_ok=True)
            _cfg.write_new(target, content, 0o644)
        if flat_files and _pld._release_id_for_files(old_files) is None:
            package = prefix / _cfg.APP / "daily_fortune"
            _cfg.safe_parent_chain(prefix, package)
            flat_backup = stage / "app/daily_fortune"
            flat_backup.mkdir()
            for relative, expected in flat_files.items():
                source = prefix / relative
                _pld.check_file(source, expected)
                _fs._write_copy_with_metadata(source, flat_backup / source.name, source.read_bytes())
                _pld.check_file(flat_backup / source.name, expected)
        _cfg.write_new(stage / _cfg.RECEIPT.name, _pld.receipt_bytes(new_files), 0o600)
        if replacement is not None and staged_launcher_rel is not None:
            staged_launcher_path = prefix / staged_launcher_rel
            _cfg.safe_parent_chain(prefix, staged_launcher_path.parent)
            _cfg.write_new(staged_launcher_path, replacement, 0o755)
        version = _pld.verify_application(stage / "app")
        backup = apply_change(
            prefix,
            draft,
            old_files,
            new_files,
            version,
            staged_launcher=staged_launcher_rel,
            backup_launcher=backup_launcher_rel,
            backup_id=backup_id,
        )

    print("更新完成。")
    print("原版本备份：{}".format(backup))
    launcher_archive = _fs._find_launcher_archive(prefix, backup_id)
    if launcher_archive is not None:
        print("原启动器同卷归档：{}".format(launcher_archive))
    with suppress(OSError):
        _prune_backups(prefix)


def _prune_backups(prefix: Path) -> None:
    """Delete all but the newest backups.

    A backup is removed only while it still matches its own record, so anything
    a user changed or added inside one is kept.
    """
    backups: list[tuple[int, Path, str]] = []
    for entry in _fs.backup_directory(prefix).iterdir():
        match = _cfg.BACKUP_UUID_NAME.fullmatch(entry.name)
        if match is not None:
            info = entry.lstat()
            if _cfg._is_plain_dir(info):
                backups.append((info.st_mtime_ns, entry, match.group("id")))
    backups.sort(reverse=True)
    removed = 0
    for _, backup, backup_id in backups[_cfg.BACKUPS_KEPT:]:
        try:
            journal = _pld._parse_journal(backup)
            inspection = _cln._verified_cleanup_subset(backup, journal, root_label=backup.name)
            if inspection.unknown or _cln._delete_verified_tree(backup, inspection):
                continue
            launcher = _fs._find_launcher_archive(prefix, backup_id)
            if launcher is not None and journal.old_files is not None and _pld._matches_file_digest(
                launcher, journal.old_files[_cfg.LAUNCHER.as_posix()],
            ):
                _mrk._remove_owned_file(launcher)
                _fs._cleanup_empty_launcher_archive_dirs(prefix, backup_id)
        except (OSError, _cfg.InstallError):
            continue
        removed += 1
    if removed:
        print("已清理 {} 份较早的备份，保留最近 {} 份。".format(removed, _cfg.BACKUPS_KEPT))


def _discard_os_metadata(prefix: Path) -> None:
    if not _cfg.exists(prefix / _cfg.RECEIPT) and not _cfg.exists(prefix / _cfg.STATE):
        return  # The directory is not ours yet.
    releases = prefix / _cfg.APP / "releases"
    directories = [prefix / _cfg.BASE, prefix / _cfg.APP, prefix / _cfg.APP / "daily_fortune", releases]
    with suppress(OSError):
        directories += [path for entry in releases.iterdir() for path in (entry, entry / "daily_fortune")]
    for directory in directories:
        with suppress(OSError, _cfg.InstallError):
            _cfg.safe_parent_chain(prefix, directory)
            for name in _cfg.OS_METADATA_NAMES:
                if _cfg.regular(directory / name):
                    (directory / name).unlink()


def _reinstall(prefix: Path) -> None:
    """Move an installation that cannot be verified aside, then install afresh.

    Nothing is deleted and state/ is never touched. If the new installation
    fails, the previous files are moved back.
    """
    base = prefix / _cfg.BASE
    bin_dir = prefix / _cfg.LAUNCHER.parent
    launcher = prefix / _cfg.LAUNCHER
    _cfg.safe_parent_chain(prefix, base)
    _cfg.safe_parent_chain(prefix, bin_dir)
    if not _cfg.exists(base):
        raise _cfg.InstallError("没有找到可修复的安装，请先执行 {}：{}".format(_cfg.INSTALL_SCRIPT, base))
    if _cfg.exists(launcher) and not (_cfg.regular(launcher) and b"DAILY_FORTUNE_HOME" in launcher.read_bytes()):
        raise _cfg.InstallError("命令文件不是由安装器生成，拒绝替换：{}".format(launcher))
    kept = {_cfg.STATE.name, _cfg.PRESERVED_DIR}
    if _cfg.WINDOWS:
        kept |= {bin_dir.name, _cfg.LOCK_NAME, _cfg.BACKUPS, _cfg.BIN_BACKUPS_DIR, _cfg.BIN_PRESERVED_DIR}
    sources = [entry for entry in sorted(base.iterdir()) if entry.name not in kept]
    # Notices about earlier conflicts point at files that are archived here.
    for name in (_cfg.CONFLICT_DELIVERY_PENDING_RECORD, _cfg.CONFLICT_DELIVERY_REPORTED_RECORD):
        if _cfg.exists(base / _cfg.PRESERVED_DIR / name):
            sources.append(base / _cfg.PRESERVED_DIR / name)
    if _cfg.exists(bin_dir):
        leftovers = ("daily-fortune-launcher-", "daily-fortune-unlink-guard-")
        sources += [
            entry for entry in sorted(bin_dir.iterdir())
            if entry == launcher or (entry.name.startswith(".") and entry.name.lstrip(".").startswith(leftovers))
        ]

    archive = _fs.preserved_directory(prefix, source=base) / (_cfg.PRESERVED_PREFIX + uuid.uuid4().hex)
    moved: list[tuple[Path, Path]] = []
    try:
        archive.mkdir(mode=0o700)
        for source in sources:
            relative = source.relative_to(base if source.is_relative_to(base) else prefix)
            target = archive / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                _fs.rename_exclusive(source, target)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                target = _fs._move_to_on_volume_archive(
                    prefix,
                    source,
                    primary_root=prefix / _cfg.BIN_PRESERVED_DIR,
                    fallback_root=bin_dir / _cfg.BIN_PRESERVED_DIR,
                    subdir_name=archive.name,
                    rel_under_archive=relative,
                )
            moved.append((source, target))
        install(prefix)
    except BaseException:
        for source, target in reversed(moved):
            with suppress(OSError):
                _fs.rename_exclusive(target, source)
            _fs._cleanup_empty_dirs_up_to(target.parent, next(p for p in target.parents if p.name == archive.name))
        with suppress(OSError):
            archive.rmdir()
        if _cfg.exists(archive):
            print("部分原有文件未能放回，仍保留在：{}".format(archive), file=sys.stderr)
        raise
    with suppress(OSError):
        archive.rmdir()
    places = sorted({archive if target.is_relative_to(archive) else target for _, target in moved})
    print("修复完成。" + ("原有程序文件已归档至：{}".format("、".join(map(str, places))) if places else ""))


@contextmanager
def _reinstalling_on_failure(prefix: Path, enabled: bool):
    try:
        yield
    except (OSError, _cfg.InstallError) as error:
        if not enabled:
            raise
        print("常规更新无法继续：{}".format(error), file=sys.stderr)
        _reinstall(prefix)


def _update_command(prefix: Path, *, repair: bool = False) -> str:
    command = ".\\update.ps1" if _cfg.WINDOWS else "sh update.sh"
    if repair:
        command += " -Repair" if _cfg.WINDOWS else " --repair"
    with suppress(OSError, _cfg.InstallError):
        if prefix == _cfg.prefix_path(default_prefix()):
            return command
    if _cfg.WINDOWS:
        return "{} -Prefix {}".format(command, _cfg.powershell_quote(prefix))
    return "{} --prefix {}".format(command, shlex.quote(str(prefix)))


def default_prefix():
    if _cfg.WINDOWS:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            app_data = Path(local_app_data)
            if not app_data.is_absolute():
                raise _cfg.InstallError("LOCALAPPDATA 必须是绝对路径。")
            return app_data / _cfg.COMMAND
    try:
        home = Path.home()
    except (OSError, RuntimeError) as error:
        raise _cfg.InstallError("无法确定用户主目录：{}".format(error)) from error
    if not home.is_absolute():
        raise _cfg.InstallError("用户主目录必须是绝对路径。")
    if not _cfg.WINDOWS:
        return home / ".local"
    return home / "AppData/Local" / _cfg.COMMAND


def _has_recoverable_windows_state(prefix: Path) -> bool:
    if not _cfg.regular(prefix / _cfg.LOCK_NAME):
        return False
    base = prefix / _cfg.BASE
    if not _cfg.exists(base):
        return False
    try:
        base_info = base.lstat()
    except OSError:
        return False
    if not _cfg._is_plain_dir(base_info):
        return False
    if (
        _cfg.exists(base / _cfg.TRANSACTION)
        or _mrk._has_pending_install_marker(prefix)
        or _mrk._is_valid_committed_marker(base / _cfg.COMMITTED_MARKER)
        or _cnf._has_valid_pending_conflict_delivery(prefix)
    ):
        return True
    staging = base / _cfg.STAGING
    if _cfg.exists(staging):
        try:
            staging_info = staging.lstat()
            if _cfg._is_plain_dir(staging_info):
                _pld._parse_journal(staging)
                return True
        except (OSError, _cfg.InstallError, UnicodeError):
            pass
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return False
    for entry in entries:
        if _cfg.MARKER_TMP_NAME.fullmatch(entry.name):
            try:
                info = entry.lstat()
                if not _cfg._is_plain_reg(info):
                    continue
                _, raw = _mrk._read_marker_temp_bytes(entry)
                if _mrk._is_disposable_marker_temp(prefix, raw):
                    return True
            except (OSError, _cfg.InstallError):
                continue
            continue
        if _cfg.INIT_INSTALL_NAME.fullmatch(entry.name) or _cfg.INIT_CHANGE_NAME.fullmatch(entry.name):
            try:
                info = entry.lstat()
                if _cfg._is_plain_dir(info):
                    return True
            except OSError:
                continue
            continue
        if _pld._parse_bin_cleanup_record(entry) is not None:
            return True
        if not _cfg.CLEANUP_UUID_NAME.fullmatch(entry.name):
            continue
        try:
            info = entry.lstat()
            if not _cfg._is_plain_dir(info):
                continue
            if not any(entry.iterdir()):
                return True
            _pld._parse_journal(entry)
            return True
        except (OSError, _cfg.InstallError, UnicodeError):
            continue
    return False


def _handle_committed_action(prefix: Path, action, committed: _mrk._CommittedAction) -> bool:
    if committed.action == "installed":
        if action is install:
            expected = _pld._expected_install_files(prefix)
            if committed.files is None or committed.files == expected:
                _rec._verify_committed_install(prefix, expected)
                _mrk._remove_pending_install_marker(prefix)
                _mrk._remove_committed_marker(prefix)
                _pld._print_install_complete(prefix)
                return True
            if _mrk.check_installation(prefix, allow_markers=True) != committed.files:
                raise _cfg.InstallError("上次安装已提交，但当前安装清单与提交记录不一致，请检查或修复后重试。")
            _pld.verify_command([str(prefix / _cfg.LAUNCHER), "--version"])
            _mrk._remove_pending_install_marker(prefix)
            _mrk._remove_committed_marker(prefix)
            return False
        actual = _mrk.check_installation(prefix, allow_markers=True)
        if committed.files is not None and actual != committed.files:
            raise _cfg.InstallError("上次安装已提交，但当前安装清单与提交记录不一致，请检查或修复后重试。")
        _mrk._remove_pending_install_marker(prefix)
        _mrk._remove_committed_marker(prefix)
        return False
    if _cfg.exists(prefix / _cfg.APP) or _cfg.exists(prefix / _cfg.LAUNCHER) or _cfg.exists(prefix / _cfg.RECEIPT):
        raise _cfg.InstallError("卸载记录与当前安装状态不一致，请检查后重试。")
    _mrk.check_base(prefix, allow_committed=True)
    _mrk._remove_pending_install_marker(prefix)
    _mrk._remove_committed_marker(prefix)
    if action is uninstall:
        _pld._print_uninstall_complete(prefix)
        return True
    return False


def main():
    if _cfg.WINDOWS:
        # Windows PowerShell and redirected output can use a legacy code page.
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="今日运势的离线用户目录安装器")
    actions = {"install": ("安装", install), "uninstall": ("卸载", uninstall), "update": ("更新", update)}
    parser.add_argument("action", choices=actions)
    location = r"%%LOCALAPPDATA%%\daily-fortune" if _cfg.WINDOWS else "~/.local"
    parser.add_argument("--prefix", help="安装根目录（默认 {}）".format(location))
    parser.add_argument(
        "--repair", action="store_true",
        help="仅用于 update：安装损坏、无法正常更新时，归档现有程序文件并重新安装",
    )
    args = parser.parse_args()
    if args.repair and args.action != "update":
        parser.error("--repair 只能与 update 一起使用。")
    label, action = actions[args.action]
    prefix = None
    created_prefix = False
    lock_existed = True
    try:
        prefix = _cfg.prefix_path(args.prefix if args.prefix is not None else default_prefix())
        if prefix == prefix.parent:
            raise _cfg.InstallError("不能以系统根目录作为安装根目录。")
        if action is install and _cfg.WINDOWS:
            # A conflict in an unrelated directory must not create an install lock.
            if not _has_recoverable_windows_state(prefix):
                _mrk.check_install_target(prefix)
            prefix_existed = _cfg.exists(prefix)
            lock_existed = _cfg.exists(prefix / _cfg.LOCK_NAME)
            try:
                prefix.mkdir(parents=True)
            except FileExistsError:
                pass
            else:
                created_prefix = not prefix_existed
        with _fs.installation_lock(prefix), _reinstalling_on_failure(prefix, args.repair):
            _discard_os_metadata(prefix)
            _ulk._recover_unlink_preserved_notices(prefix)
            _cnf._replay_conflict_deliveries(prefix)
            if _mrk._has_uncommitted_initial_install(prefix):
                _mrk._ensure_pending_install_marker(prefix)
                if action is install:
                    lock_existed = True
            cleanup = _cln._cleanup_stale_staging(prefix)
            recovered = _rec.recover_change(prefix)
            committed = _mrk._read_committed_marker(prefix) if recovered is None else None
            _ulk._cleanup_orphan_bin_unlink_artifacts(
                prefix,
                allow_mutation=(
                    recovered is not None
                    or cleanup.staging_outcome is not None
                    or cleanup.cleaned_records
                    or committed is not None
                    or _mrk._has_pending_install_marker(prefix)
                    or _ulk._has_valid_receipt(prefix)
                ),
            )
            if (
                recovered is None
                and committed is None
                and (cleanup.staging_outcome == "reverted_install" or _mrk._has_pending_install_marker(prefix))
                and not _cfg.exists(prefix / _cfg.APP)
                and not _cfg.exists(prefix / _cfg.RECEIPT)
            ):
                recovered = "reverted_install"
            if recovered is None and committed is not None:
                if _handle_committed_action(prefix, action, committed):
                    return 0
            if recovered == "reverted_install":
                if action is uninstall:
                    if _cfg.exists(prefix / _cfg.APP) or _cfg.exists(prefix / _cfg.LAUNCHER) or _cfg.exists(prefix / _cfg.RECEIPT):
                        raise _cfg.InstallError("未完成安装仍有残留目标，尚未完成卸载，请检查后重试。")
                    _mrk.check_base(prefix)
                    _mrk._remove_pending_install_marker(prefix)
                    print("已撤销上次未完成的首次安装，当前已无已安装程序。")
                    _pld._print_uninstall_complete(prefix)
                    return 0
                if action is update:
                    _mrk._ensure_pending_install_marker(prefix)
                    print("已撤销上次未完成的首次安装，继续使用当前源码安装。")
                    install(prefix)
                    return 0
                _mrk._ensure_pending_install_marker(prefix)
                lock_existed = True
                print("已撤销上次未完成的首次安装，继续安装。")
            elif recovered:
                print("已恢复上次未完成的安装变更。")
            elif cleanup.staging_outcome == "cleaned_staging":
                print("已清理上次未完成的安装暂存。")
            action(prefix)
    except (OSError, _cfg.InstallError) as error:
        if action is install and _cfg.WINDOWS and prefix is not None:
            _cleanup_failed_windows_install(prefix, created_prefix, lock_existed)
        print("{}失败：{}".format(label, error), file=sys.stderr)
        if prefix is not None:
            if action is install and _cfg.exists(prefix / _cfg.APP):
                print("此处已有安装。更新请运行 {}；程序文件缺失或损坏时运行 {}。".format(
                    _update_command(prefix), _update_command(prefix, repair=True)), file=sys.stderr)
            elif isinstance(error, _cfg._DamagedInstallation):
                print("请在源码目录运行 {} 修复，再重试。现有程序文件会先归档，抽签记录不受影响。".format(
                    _update_command(prefix, repair=True)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if action is install and _cfg.WINDOWS and prefix is not None:
            _cleanup_failed_windows_install(prefix, created_prefix, lock_existed)
        print("{}已中断。".format(label), file=sys.stderr)
        return 130
    return 0


def _cleanup_failed_windows_install(prefix, created_prefix, lock_existed):
    if not lock_existed:
        lock = prefix / _cfg.LOCK_NAME
        if _cfg.regular(lock):
            with suppress(OSError):
                lock.unlink()
    if created_prefix:
        with suppress(OSError):
            prefix.rmdir()

if __name__ == "__main__":
    sys.exit(main())
