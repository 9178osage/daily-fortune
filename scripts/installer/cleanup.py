"""Transaction preparation, staged cleanup, extra quarantining, and retirement."""
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import stat
import sys
from typing import Callable, Optional
import uuid

from . import config as _cfg
from . import fs_ops as _fs
from . import payloads as _pld
from . import markers as _mrk
from . import unlink_safe as _ulk
from . import conflicts as _cnf


def _add_expected_tree(
    prefix_rel: Path,
    files: dict[str, str],
    *,
    include_launcher: bool,
    expected_dirs: set[str],
    expected_files: dict[str, Optional[str]],
    expected_receipts: dict[str, dict[str, str]],
) -> None:
    if prefix_rel != Path():
        expected_dirs.add(prefix_rel.as_posix())
    expected_dirs.add((prefix_rel / "app").as_posix())
    rid = _pld._release_id_for_files(files)
    if _pld._has_flat_package(files):
        expected_dirs.add((prefix_rel / "app/daily_fortune").as_posix())
    if rid is not None:
        expected_dirs.add((prefix_rel / "app/releases").as_posix())
        expected_dirs.add((prefix_rel / "app/releases" / rid).as_posix())
        expected_dirs.add((prefix_rel / "app/releases" / rid / "daily_fortune").as_posix())
    launcher_key = _cfg.LAUNCHER.as_posix()
    for relative, expected_hash in files.items():
        if relative == launcher_key:
            if include_launcher:
                expected_dirs.add((prefix_rel / _cfg.LAUNCHER.parent).as_posix())
                expected_files[(prefix_rel / _cfg.LAUNCHER).as_posix()] = expected_hash
        else:
            sub = Path(relative).relative_to(_cfg.APP)
            expected_files[(prefix_rel / "app" / sub).as_posix()] = expected_hash
    receipt_rel = (prefix_rel / _cfg.RECEIPT.name).as_posix()
    expected_files[receipt_rel] = None
    expected_receipts[receipt_rel] = files


def _inspect_tree_entries(
    root: Path,
    *,
    expected_dirs: set[str],
    expected_files: dict[str, Optional[str]],
    expected_receipts: dict[str, dict[str, str]],
    expected_journal: dict[str, object],
    root_label: str,
) -> _cfg._TreeInspection:
    unknown: list[str] = []
    verified_files: list[_cfg._VerifiedFile] = []
    verified_dirs: list[Path] = []

    def scan(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            rel = directory.relative_to(root).as_posix()
            unknown.append(rel if rel != "." else root_label)
            return
        for entry in entries:
            rel_path = entry.relative_to(root)
            rel = rel_path.as_posix()
            try:
                info = entry.lstat()
            except OSError:
                unknown.append(rel)
                continue
            if stat.S_ISDIR(info.st_mode) and not _cfg.reparse_point(info):
                if rel not in expected_dirs:
                    unknown.append(rel)
                else:
                    scan(entry)
                    verified_dirs.append(rel_path)
                continue
            if (
                rel not in expected_files
                or not stat.S_ISREG(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or _cfg.reparse_point(info)
            ):
                unknown.append(rel)
                continue
            try:
                if rel == _cfg.JOURNAL:
                    if _cfg.read_json(entry, "安装恢复记录") != expected_journal:
                        unknown.append(rel)
                    else:
                        verified_files.append(
                            _cfg._VerifiedFile.from_stat(
                                rel_path,
                                info,
                                rel=rel,
                                expected_kind="journal",
                                expected_journal=expected_journal,
                            )
                        )
                elif rel in expected_receipts:
                    expected_receipt = expected_receipts[rel]
                    if _pld.read_receipt(entry) != expected_receipt:
                        unknown.append(rel)
                    else:
                        verified_files.append(
                            _cfg._VerifiedFile.from_stat(
                                rel_path,
                                info,
                                rel=rel,
                                expected_kind="receipt",
                                expected_receipt=expected_receipt,
                            )
                        )
                else:
                    expected_hash = expected_files[rel]
                    with entry.open("rb") as stream:
                        _, actual_hash = _ulk._stream_sha256(stream)
                    if expected_hash is None or actual_hash != expected_hash:
                        unknown.append(rel)
                    else:
                        verified_files.append(
                            _cfg._VerifiedFile.from_stat(
                                rel_path,
                                info,
                                rel=rel,
                                expected_hash=expected_hash,
                            )
                        )
            except (OSError, _cfg.InstallError, UnicodeError):
                unknown.append(rel)

    scan(root)
    return _cfg._TreeInspection(unknown=unknown, files=verified_files, dirs=verified_dirs)


def _allow_preserved_source_record(
    prefix: Optional[Path],
    directory: Path,
    expected_files: dict[str, Optional[str]],
) -> None:
    if prefix is None:
        return
    rec_path = directory / _cfg.PRESERVED_SOURCE_RECORD
    if not _cfg.exists(rec_path):
        return
    if _cnf._parse_preserved_source_record(prefix, rec_path) is not None:
        expected_files[_cfg.PRESERVED_SOURCE_RECORD] = _cfg.digest(rec_path.read_bytes())


def _verified_cleanup_subset(
    directory: Path,
    journal: _cfg._Journal,
    *,
    root_label: str,
    prefix: Optional[Path] = None,
) -> _cfg._TreeInspection:
    expected_dirs: set[str] = set()
    expected_files: dict[str, Optional[str]] = {_cfg.JOURNAL: None}
    expected_receipts: dict[str, dict[str, str]] = {}
    if journal.old_files is not None:
        _add_expected_tree(
            Path(),
            journal.old_files,
            include_launcher=True,
            expected_dirs=expected_dirs,
            expected_files=expected_files,
            expected_receipts=expected_receipts,
        )
    if journal.new_files is not None:
        _add_expected_tree(
            Path("new"),
            journal.new_files,
            include_launcher=True,
            expected_dirs=expected_dirs,
            expected_files=expected_files,
            expected_receipts=expected_receipts,
        )
    _allow_preserved_source_record(prefix, directory, expected_files)
    return _inspect_tree_entries(
        directory,
        expected_dirs=expected_dirs,
        expected_files=expected_files,
        expected_receipts=expected_receipts,
        expected_journal=journal.to_dict(),
        root_label=root_label,
    )


def _cleanup_registered_bin_file_detailed(
    prefix: Path,
    rel_path: str,
    candidate_hashes: list[str],
    *,
    keep_last_name: bool = True,
) -> _cfg._BinCleanupOutcome:
    target = prefix / rel_path
    if sys.platform != "win32":
        quarantine_issue = _ulk._recover_quarantined_bin_target(prefix, target)
        if quarantine_issue is not None:
            return _cfg._BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=quarantine_issue)
    if not _cfg.exists(target):
        guard_issue = _ulk._cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=keep_last_name,
        )
        if guard_issue is not None:
            return _cfg._BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=guard_issue)
        return _cfg._BinCleanupOutcome(status="cleaned", rel_path=rel_path)
    try:
        _cfg.safe_parent_chain(prefix, target.parent)
        info = target.lstat()
    except (OSError, _cfg.InstallError) as error:
        print("暂存启动器校验失败，已保留原文件：{}（{}）".format(target, error), file=sys.stderr)
        return _cfg._BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
        print("暂存启动器不是普通文件或为符号链接，已保留原文件：{}".format(target), file=sys.stderr)
        return _cfg._BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    try:
        actual_hash = _cfg.digest(target.read_bytes())
    except OSError as error:
        print("暂存启动器读取失败，已保留原文件：{}（{}）".format(target, error), file=sys.stderr)
        return _cfg._BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    if actual_hash not in candidate_hashes:
        _ulk._cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=keep_last_name,
        )
        print("暂存启动器含未验证内容或无法删除，已保留原文件：{}".format(target), file=sys.stderr)
        return _cfg._BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    if not keep_last_name:
        try:
            _mrk._remove_owned_file(target)
        except (OSError, _cfg.InstallError) as error:
            if _cfg.exists(target):
                return _cfg._BinCleanupOutcome(
                    status="unlink_failed", rel_path=rel_path, issue=str(error), matched_hash=actual_hash,
                )
        guard_issue = _ulk._cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=False,
        )
        if guard_issue is not None:
            return _cfg._BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=guard_issue)
        return _cfg._BinCleanupOutcome(status="cleaned", rel_path=rel_path)
    item = _cfg._VerifiedFile.from_stat(
        Path(rel_path),
        info,
        rel=rel_path,
        expected_hash=actual_hash,
    )
    issue = _ulk._unlink_verified_file(
        prefix,
        item,
        verify_identity=True,
        prefix=prefix,
    )
    if issue is None:
        guard_issue = _ulk._cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=True,
        )
        if guard_issue is not None:
            return _cfg._BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=guard_issue)
        return _cfg._BinCleanupOutcome(status="cleaned", rel_path=rel_path)
    if issue == rel_path:
        print("暂存启动器含未验证内容或无法删除，已保留原文件：{}".format(target), file=sys.stderr)
        return _cfg._BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=issue)
    return _cfg._BinCleanupOutcome(
        status="unlink_failed",
        rel_path=rel_path,
        issue=issue,
        matched_hash=actual_hash,
    )


def _cleanup_staged_launcher(
    prefix: Path,
    journal: _cfg._Journal,
    *,
    record_retry: bool = False,
    archive_old_on_commit: bool = False,
) -> Optional[str]:
    launcher_key = _cfg.LAUNCHER.as_posix()
    old_launcher_hash = journal.old_files[launcher_key] if journal.old_files is not None else None
    new_launcher_hash = journal.new_files[launcher_key] if journal.new_files is not None else None
    # Someone may still be saving the launcher an update replaces. Uninstalling, or
    # undoing a first install, deliberately removes an unmodified one for good.
    updating = journal.old_files is not None and journal.new_files is not None
    candidate_hashes: list[str] = []
    if archive_old_on_commit:
        if new_launcher_hash is not None and new_launcher_hash != old_launcher_hash:
            candidate_hashes.append(new_launcher_hash)
    else:
        if new_launcher_hash is not None:
            candidate_hashes.append(new_launcher_hash)
        if old_launcher_hash is not None and old_launcher_hash not in candidate_hashes:
            candidate_hashes.append(old_launcher_hash)
    issues: list[str] = []
    for rel_path in (journal.staged_launcher, journal.backup_launcher):
        if rel_path is None:
            continue
        target = prefix / rel_path
        if sys.platform != "win32":
            quarantine_issue = _ulk._recover_quarantined_bin_target(prefix, target)
            if quarantine_issue is not None:
                issues.append(quarantine_issue)
                continue
        if (
            archive_old_on_commit
            and old_launcher_hash is not None
            and old_launcher_hash != new_launcher_hash
            and _cfg.exists(target)
        ):
            try:
                _cfg.safe_parent_chain(prefix, target.parent)
                info = target.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and not stat.S_ISLNK(info.st_mode)
                    and not _cfg.reparse_point(info)
                    and _cfg.digest(target.read_bytes()) == old_launcher_hash
                    and _fs._find_launcher_archive(prefix, journal.backup_id) is None
                ):
                    archived_old = _fs._archive_launcher_on_volume(prefix, target, backup_id=journal.backup_id)
                    if not _pld._matches_file_digest(archived_old, old_launcher_hash):
                        issues.append(str(archived_old))
                    guard_issue = _ulk._cleanup_target_bin_guards(
                        prefix, target, candidate_hashes, keep_last_name=True,
                    )
                    if guard_issue is not None:
                        issues.append(guard_issue)
                    continue
            except (OSError, _cfg.InstallError) as error:
                print("暂存启动器校验失败，已保留原文件：{}（{}）".format(target, error), file=sys.stderr)
                issues.append(rel_path)
                continue
        if not candidate_hashes:
            if _cfg.exists(target):
                print("暂存启动器含未验证内容或无法删除，已保留原文件：{}".format(target), file=sys.stderr)
                issues.append(rel_path)
            continue
        outcome = _cleanup_registered_bin_file_detailed(
            prefix, rel_path, candidate_hashes, keep_last_name=updating,
        )
        if outcome.status == "unlink_failed":
            if record_retry and outcome.matched_hash is not None:
                record = _pld._write_bin_cleanup_record(prefix, rel_path, outcome.matched_hash)
                print(
                    "暂存启动器已核验但暂时无法删除（{}），已登记待下次维护重试清理：{}".format(
                        prefix / rel_path,
                        record,
                    ),
                    file=sys.stderr,
                )
            elif outcome.issue is not None:
                print(
                    "暂存启动器含未验证内容或无法删除，已保留原文件：{}".format(prefix / rel_path),
                    file=sys.stderr,
                )
                issues.append(outcome.issue)
        elif outcome.issue is not None:
            issues.append(outcome.issue)

    archive_path = _fs._find_launcher_archive(prefix, journal.backup_id)
    if archive_old_on_commit:
        if archive_path is not None and (
            old_launcher_hash is None or not _pld._matches_file_digest(archive_path, old_launcher_hash)
        ):
            archive_label = (
                archive_path.relative_to(prefix).as_posix()
                if archive_path.is_relative_to(prefix)
                else str(archive_path)
            )
            issues.append(archive_label)
    else:
        if (
            archive_path is not None
            and new_launcher_hash is not None
            and (old_launcher_hash is None or new_launcher_hash != old_launcher_hash)
            and _pld._matches_file_digest(archive_path, new_launcher_hash)
        ):
            archive_root = archive_path.parent
            if archive_path.is_relative_to(prefix / _cfg.BIN_BACKUPS_DIR):
                safe_root = prefix / _cfg.BIN_BACKUPS_DIR
            else:
                safe_root = prefix / _cfg.LAUNCHER.parent / _cfg.BIN_BACKUPS_DIR
            with suppress(OSError, _cfg.InstallError):
                _cfg.safe_parent_chain(prefix, archive_root)
            try:
                _ulk._unlink_verified_replaced_source(
                    archive_path,
                    new_launcher_hash,
                    safe_root,
                    prefix=prefix,
                )
            except (OSError, _cfg.InstallError) as error:
                print("原启动器归档暂存含未验证内容或无法清理：{}（{}）".format(archive_path, error), file=sys.stderr)
                issues.append(str(archive_path))
        _fs._cleanup_empty_launcher_archive_dirs(prefix, journal.backup_id)
    return "、".join(issues) if issues else None


def _delete_verified_tree(
    directory: Path,
    inspection: _cfg._TreeInspection,
    *,
    prefix: Optional[Path] = None,
) -> list[str]:
    leftovers: list[str] = []
    journal_item: Optional[_cfg._VerifiedFile] = None
    for item in inspection.files:
        if item.rel == _cfg.JOURNAL:
            journal_item = item
            continue
        failure = _ulk._unlink_verified_file(
            directory,
            item,
            verify_identity=True,
            prefix=prefix,
        )
        if failure is not None:
            leftovers.append(failure)
    for rel_dir in inspection.dirs:
        subdir = directory / rel_dir
        try:
            info = subdir.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
                leftovers.append(rel_dir.as_posix())
                continue
            subdir.rmdir()
        except FileNotFoundError:
            continue
        except OSError:
            leftovers.append(rel_dir.as_posix())
    if leftovers:
        return leftovers
    try:
        remaining = sorted(entry.name for entry in directory.iterdir())
    except OSError as error:
        return [f"{directory.name}（{error}）"]
    unexpected_root = [name for name in remaining if name != _cfg.JOURNAL]
    if unexpected_root:
        return unexpected_root
    if journal_item is not None:
        failure = _ulk._unlink_verified_file(directory, journal_item, verify_identity=True)
        if failure is not None:
            return [failure]
    elif _cfg.JOURNAL in remaining:
        return [_cfg.JOURNAL]
    try:
        directory.rmdir()
    except FileNotFoundError:
        return []
    except OSError as error:
        return [f"{directory.name}（{error}）"]
    return []


def _preserve_unverified_directory(
    prefix: Path,
    directory: Path,
    message_prefix: str,
    *,
    before_move: Optional[Callable[[Path], None]] = None,
) -> Path:
    destination = (
        _fs._move_to_preserved(prefix, directory, before_move=before_move)
        if before_move is not None
        else _fs._move_to_preserved(prefix, directory)
    )
    print("{}，已保留至：{}".format(message_prefix, destination), file=sys.stderr)
    return destination


def _committed_action_for_cleanup(
    journal: Optional[_cfg._Journal],
    tag: Optional[str],
) -> Optional[_mrk._CommittedAction]:
    if journal is None:
        if tag == "installed":
            return _mrk._CommittedAction(action="installed")
        if tag == "uninstalled":
            return _mrk._CommittedAction(action="uninstalled")
        return None
    if tag in {None, "installed"} and journal.old_files is None and journal.new_files is not None:
        return _mrk._CommittedAction(action="installed", files=journal.new_files)
    if tag in {None, "uninstalled"} and journal.old_files is not None and journal.new_files is None:
        return _mrk._CommittedAction(action="uninstalled")
    return None


def _cleanup_verified_directory(
    prefix: Path,
    directory: Path,
    *,
    label: str,
    allow_empty_rmdir: bool = False,
    promote_commit: bool = False,
    cleanup_tag: Optional[str] = None,
) -> _cfg._CleanupResult:
    try:
        entries = list(directory.iterdir())
    except OSError as error:
        dest = _preserve_unverified_directory(prefix, directory, "{}不可读取（{}）".format(label, error))
        return _cfg._CleanupResult(preserved=dest)
    if not entries:
        if allow_empty_rmdir:
            if promote_commit:
                committed = _committed_action_for_cleanup(None, cleanup_tag)
                if committed is not None:
                    _mrk._write_committed_marker(prefix, committed, replace_existing=False)
            try:
                directory.rmdir()
                return _cfg._CleanupResult(empty_removed=True)
            except OSError as error:
                dest = _preserve_unverified_directory(
                    prefix,
                    directory,
                    "{}为空且清理失败（{}）".format(label, error),
                )
                return _cfg._CleanupResult(preserved=dest)
        dest = _preserve_unverified_directory(prefix, directory, "{}为空且缺少有效恢复记录".format(label))
        return _cfg._CleanupResult(preserved=dest)
    try:
        journal = _pld._parse_journal(directory)
    except (OSError, _cfg.InstallError, UnicodeError) as error:
        dest = _preserve_unverified_directory(prefix, directory, "{}缺少有效恢复记录（{}）".format(label, error))
        return _cfg._CleanupResult(preserved=dest)
    stale_preserved_source: Optional[tuple[Path, str, Path]] = None
    if _cfg.exists(directory / _cfg.PRESERVED_SOURCE_RECORD):
        parsed_rec = _cnf._parse_preserved_source_record(prefix, directory / _cfg.PRESERVED_SOURCE_RECORD)
        if parsed_rec is not None:
            stale_preserved_source = (parsed_rec[0], parsed_rec[1], parsed_rec[3])
    launcher_issue = _cleanup_staged_launcher(prefix, journal)
    inspection = _verified_cleanup_subset(directory, journal, root_label=directory.name, prefix=prefix)
    unknown = list(inspection.unknown)
    if launcher_issue is not None:
        unknown.append(launcher_issue)
    if unknown:
        dest = _preserve_unverified_directory(
            prefix,
            directory,
            "{}含未知或未验证文件（{}）".format(label, "、".join(unknown)),
        )
        return _cfg._CleanupResult(
            old_files=journal.old_files,
            new_files=journal.new_files,
            journal_valid=True,
            preserved=dest,
        )
    if promote_commit:
        committed = _committed_action_for_cleanup(journal, cleanup_tag)
        if committed is not None:
            _mrk._write_committed_marker(prefix, committed, replace_existing=False)
    leftovers = _delete_verified_tree(directory, inspection, prefix=prefix)
    if leftovers or _cfg.exists(directory):
        detail = "、".join(leftovers) if leftovers else directory.name
        dest = _preserve_unverified_directory(
            prefix,
            directory,
            "{}部分内容未能删除（{}）".format(label, detail),
        )
        return _cfg._CleanupResult(
            old_files=journal.old_files,
            new_files=journal.new_files,
            journal_valid=True,
            preserved=dest,
        )
    _report_preserved_source_cleanup(stale_preserved_source)
    return _cfg._CleanupResult(
        old_files=journal.old_files,
        new_files=journal.new_files,
        journal_valid=True,
    )


def _report_preserved_source_cleanup(
    stale_preserved_source: Optional[tuple[Path, str, Path]],
) -> None:
    if stale_preserved_source is None:
        return
    arch_file, exp_hash, matched_root = stale_preserved_source
    if not _cfg.exists(arch_file):
        return
    try:
        _cfg.safe_parent_chain(matched_root, arch_file.parent)
    except (OSError, _cfg.InstallError):
        return
    if _pld._matches_file_digest(arch_file, exp_hash):
        print("跨卷恢复已保留原启动器对象至：{}".format(arch_file))
    elif _cfg.regular(arch_file):
        print("跨卷恢复原启动器归档在清理期间被外部修改，已保留文件：{}".format(arch_file), file=sys.stderr)


@contextmanager
def prepare_change(
    prefix,
    old_files: Optional[dict[str, str]] = None,
    new_files: Optional[dict[str, str]] = None,
    *,
    staged_launcher: Optional[str] = None,
    backup_launcher: Optional[str] = None,
    backup_id: Optional[str] = None,
):
    if old_files is None and new_files is None:
        raise _cfg.InstallError("安装变更缺少有效的版本清单。")
    base = prefix / _cfg.BASE
    _cfg.safe_parent_chain(prefix, base)
    draft = base / _cfg.STAGING
    if _cfg.exists(draft):
        raise _cfg.InstallError("检测到未清理的暂存目录：{}".format(draft))
    init_kind = "install" if old_files is None else "change"
    init_dir = base / f"{_cfg.INIT_PREFIX}{init_kind}-{uuid.uuid4().hex}"
    init_dir.mkdir(mode=0o700)
    journal_obj = _cfg._Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )
    try:
        _cfg.write_new(
            init_dir / _cfg.JOURNAL,
            json.dumps(journal_obj.to_dict(), ensure_ascii=False).encode("utf-8"),
            0o600,
            sync=True,
        )
        _fs._rename_no_replace(init_dir, draft)
    except BaseException:
        if _cfg.exists(init_dir):
            with suppress(OSError, _cfg.InstallError):
                _cleanup_verified_directory(
                    prefix,
                    init_dir,
                    label="暂存初始化目录",
                    allow_empty_rmdir=True,
                )
        raise
    try:
        yield draft
    finally:
        if _cfg.exists(draft):
            with suppress(OSError, _cfg.InstallError):
                _cleanup_verified_directory(prefix, draft, label="暂存目录")


def _cleanup_stale_staging(prefix: Path) -> _cfg._StaleCleanupReport:
    base = prefix / _cfg.BASE
    if not _cfg.exists(base):
        return _cfg._StaleCleanupReport()
    _cfg.safe_parent_chain(prefix, base)
    reverted_install = False
    cleaned_staging = False
    cleaned_records = False
    staging = base / _cfg.STAGING
    if _cfg.exists(staging):
        info = staging.lstat()
        if not stat.S_ISDIR(info.st_mode) or _cfg.reparse_point(info):
            raise _cfg.InstallError("暂存目录不是普通目录或为符号链接，已停止：{}".format(staging))
        result = _cleanup_verified_directory(prefix, staging, label="暂存目录", allow_empty_rmdir=False)
        if result.journal_valid:
            if result.old_files is None:
                reverted_install = True
            else:
                cleaned_staging = True
    for entry in sorted(base.iterdir()):
        if entry.name.startswith(_cfg.MARKER_TMP_PREFIX):
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or _cfg.reparse_point(info):
                raise _cfg.InstallError("临时标记文件不是普通文件或为符号链接，已停止：{}".format(entry))
            if _cfg.MARKER_TMP_NAME.fullmatch(entry.name) is None:
                _preserve_unverified_directory(prefix, entry, "临时标记文件名称非程序生成")
                continue
            try:
                fd_info, raw = _mrk._read_marker_temp_bytes(entry)
                if not _mrk._is_disposable_marker_temp(prefix, raw):
                    _preserve_unverified_directory(prefix, entry, "临时标记文件内容异常")
                    continue
                post_info = entry.lstat()
                if (post_info.st_dev, post_info.st_ino, post_info.st_size) != (
                    fd_info.st_dev,
                    fd_info.st_ino,
                    fd_info.st_size,
                ):
                    _preserve_unverified_directory(prefix, entry, "临时标记文件在校验期间发生变化")
                    continue
                entry.unlink()
            except OSError as error:
                _preserve_unverified_directory(prefix, entry, "临时标记文件清理失败（{}）".format(error))
        elif entry.name.startswith(_cfg.INIT_PREFIX):
            info = entry.lstat()
            if not stat.S_ISDIR(info.st_mode) or _cfg.reparse_point(info):
                raise _cfg.InstallError("暂存初始化目录不是普通目录或为符号链接，已停止：{}".format(entry))
            is_install_init = bool(_cfg.INIT_INSTALL_NAME.fullmatch(entry.name))
            is_change_init = bool(_cfg.INIT_CHANGE_NAME.fullmatch(entry.name))
            if not (is_install_init or is_change_init):
                _preserve_unverified_directory(prefix, entry, "暂存初始化目录名称非程序生成")
                continue
            result = _cleanup_verified_directory(
                prefix,
                entry,
                label="暂存初始化目录",
                allow_empty_rmdir=True,
            )
            if (result.journal_valid and result.old_files is None) or is_install_init:
                reverted_install = True
            elif result.journal_valid or is_change_init:
                cleaned_staging = True
        elif entry.name.startswith(_cfg.BIN_CLEANUP_PREFIX):
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or _cfg.reparse_point(info):
                raise _cfg.InstallError("暂存启动器清理记录不是普通文件或为符号链接，已停止：{}".format(entry))
            parsed_bin = _pld._parse_bin_cleanup_record(entry)
            if parsed_bin is None:
                _preserve_unverified_directory(prefix, entry, "暂存启动器清理记录异常")
                continue
            cleaned_records = True
            rel_path, hashes = parsed_bin
            outcome = _cleanup_registered_bin_file_detailed(prefix, rel_path, hashes)
            if outcome.status == "unlink_failed":
                print(
                    "遗留暂存启动器仍无法删除（{}），已保留清理记录等待重试：{}".format(
                        outcome.issue or rel_path,
                        entry,
                    ),
                    file=sys.stderr,
                )
                continue
            try:
                _mrk._remove_owned_file(entry)
            except (OSError, _cfg.InstallError) as error:
                _preserve_unverified_directory(prefix, entry, "暂存启动器清理记录删除失败（{}）".format(error))
        elif entry.name.startswith(_cfg.CLEANUP_PREFIX):
            info = entry.lstat()
            if not stat.S_ISDIR(info.st_mode) or _cfg.reparse_point(info):
                raise _cfg.InstallError("清理目录不是普通目录或为符号链接，已停止：{}".format(entry))
            match = _cfg.CLEANUP_UUID_NAME.fullmatch(entry.name)
            if match is None:
                _preserve_unverified_directory(prefix, entry, "清理目录名称非程序生成")
                continue
            tag = match.group("phase")
            result = _cleanup_verified_directory(
                prefix,
                entry,
                label="遗留清理目录",
                allow_empty_rmdir=True,
                promote_commit=True,
                cleanup_tag=tag,
            )
            if result.journal_valid or result.empty_removed:
                cleaned_records = True
    staging_outcome: Optional[str] = None
    if reverted_install:
        staging_outcome = "reverted_install"
    elif cleaned_staging:
        staging_outcome = "cleaned_staging"
    return _cfg._StaleCleanupReport(
        staging_outcome=staging_outcome,
        cleaned_records=cleaned_records,
    )


def _verify_expected_tree_files(
    root: Path,
    expected_files: dict[str, str],
    allow_modified_out: Optional[set[Path]],
) -> None:
    for relative, value in expected_files.items():
        path = root / relative
        if allow_modified_out is None:
            _pld.check_file(path, value)
        elif not _cfg.regular(path):
            raise _cfg.InstallError("文件已改动、缺失或为符号链接：{}".format(path))
        elif _cfg.digest(path.read_bytes()) != value:
            allow_modified_out.add(path)


def _quarantine_extra_entries_in_dirs(
    root: Path,
    required_dirs: tuple[Path, ...],
    allowed_child_dirs: dict[Path, set[str]],
    expected_files: dict[str, str],
    quarantine_root: Path,
    quarantine_subpath: Path = Path(),
    *,
    trusted_root: Path,
    allow_modified_out: Optional[set[Path]] = None,
) -> bool:
    for directory in required_dirs:
        _cfg.safe_parent_chain(trusted_root, directory)
        if not _cfg.exists(directory):
            raise _cfg.InstallError("程序目录缺失：{}".format(directory))
        info = directory.lstat()
        if not _cfg._is_plain_dir(info):
            raise _cfg.InstallError("程序目录不是普通目录或为符号链接，已停止：{}".format(directory))
    _verify_expected_tree_files(root, expected_files, allow_modified_out)
    extras: list[Path] = []
    for directory in required_dirs:
        dir_rel = directory.relative_to(root)
        allowed_names = set(allowed_child_dirs[directory])
        for relative in expected_files:
            if Path(relative).parent == dir_rel:
                allowed_names.add(Path(relative).name)
        for entry in sorted(directory.iterdir()):
            if entry.name not in allowed_names:
                extras.append(entry)
    quarantined = False
    quarantine_base = quarantine_root / quarantine_subpath
    for entry in extras:
        if not os.access(entry.parent, os.R_OK | os.W_OK | os.X_OK):
            raise _cfg.InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(entry.parent))
        _pld.check_removable(entry.parent)
        rel = entry.relative_to(root)
        target = quarantine_base / rel
        _cfg.safe_parent_chain(quarantine_root.parent, quarantine_root)
        quarantine_root.mkdir(mode=0o700, exist_ok=True)
        if quarantine_subpath != Path():
            _cfg.safe_parent_chain(quarantine_root, quarantine_base)
            quarantine_base.mkdir(parents=True, mode=0o700, exist_ok=True)
        if rel.parent != Path():
            _cfg.safe_parent_chain(quarantine_base, target.parent)
            target.parent.mkdir(parents=True, exist_ok=True)
        if _cfg.exists(target):
            target = target.with_name(f"{target.name}-{uuid.uuid4().hex}")
        _fs.rename_exclusive(entry, target)
        quarantined = True
    return quarantined


def _quarantine_extra_dir_entries(
    directory: Path,
    allowed_names: set[str],
    quarantine_root: Path,
    quarantine_subpath: Path,
    *,
    trusted_root: Path,
) -> bool:
    if not _cfg.exists(directory):
        return False
    _cfg.safe_parent_chain(trusted_root, directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
        raise _cfg.InstallError("程序目录不是普通目录或为符号链接，已停止：{}".format(directory))
    extras = [entry for entry in sorted(directory.iterdir()) if entry.name not in allowed_names]
    if not extras:
        return False
    if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
        raise _cfg.InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(directory))
    _pld.check_removable(directory)
    quarantine_base = quarantine_root / quarantine_subpath
    for entry in extras:
        _cfg.safe_parent_chain(quarantine_root.parent, quarantine_root)
        quarantine_root.mkdir(mode=0o700, exist_ok=True)
        if quarantine_subpath != Path():
            _cfg.safe_parent_chain(quarantine_root, quarantine_base)
            quarantine_base.mkdir(parents=True, mode=0o700, exist_ok=True)
        target = quarantine_base / entry.name
        if _cfg.exists(target):
            target = target.with_name(f"{target.name}-{uuid.uuid4().hex}")
        _fs.rename_exclusive(entry, target)
    return True


def _quarantine_extra_app_entries(
    app: Path,
    files: dict[str, str],
    quarantine_root: Path,
    *,
    trusted_root: Path,
) -> bool:
    rid = _pld._release_id_for_files(files)
    if rid is None:
        package = app / "daily_fortune"
        required_dirs: tuple[Path, ...] = (app, package)
        allowed_child_dirs: dict[Path, set[str]] = {app: {"daily_fortune"}, package: set()}
    else:
        releases_dir = app / "releases"
        release_dir = releases_dir / rid
        package = release_dir / "daily_fortune"
        required_dirs = (app, releases_dir, release_dir, package)
        allowed_child_dirs = {
            app: {"releases"},
            releases_dir: {rid},
            release_dir: {"daily_fortune"},
            package: set(),
        }
        if _pld._has_flat_package(files):
            flat = app / "daily_fortune"
            required_dirs += (flat,)
            allowed_child_dirs[app].add(flat.name)
            allowed_child_dirs[flat] = set()
    expected = {
        Path(relative).relative_to(_cfg.APP).as_posix(): value
        for relative, value in files.items()
        if relative != _cfg.LAUNCHER.as_posix()
    }
    quarantined = _quarantine_extra_entries_in_dirs(
        app,
        required_dirs,
        allowed_child_dirs,
        expected,
        quarantine_root,
        trusted_root=trusted_root,
    )
    _pld.check_application(app, files)
    return quarantined


def _quarantine_extra_code_entries(
    code_dir: Path,
    code_rel: Path,
    files: dict[str, str],
    quarantine_root: Path,
    *,
    trusted_root: Path,
    allow_modified_out: Optional[set[Path]] = None,
) -> bool:
    code_prefix = _cfg.APP / code_rel
    expected = {
        Path(relative).relative_to(code_prefix).as_posix(): value
        for relative, value in files.items()
        if Path(relative).is_relative_to(code_prefix)
    }
    if code_rel == Path("daily_fortune"):
        required_dirs: tuple[Path, ...] = (code_dir,)
        allowed_child_dirs: dict[Path, set[str]] = {code_dir: set()}
        allowed_subdirs: set[Path] = set()
    else:
        package = code_dir / "daily_fortune"
        required_dirs = (code_dir, package)
        allowed_child_dirs = {code_dir: {"daily_fortune"}, package: set()}
        allowed_subdirs = {package}
    quarantined = _quarantine_extra_entries_in_dirs(
        code_dir,
        required_dirs,
        allowed_child_dirs,
        expected,
        quarantine_root,
        quarantine_subpath=code_rel,
        trusted_root=trusted_root,
        allow_modified_out=allow_modified_out,
    )
    _cfg.safe_parent_chain(trusted_root, required_dirs[-1])
    actual: set[str] = set()
    for current, directories, names in os.walk(code_dir, followlinks=False):
        for name in directories:
            path = Path(current) / name
            if path not in allowed_subdirs:
                raise _cfg.InstallError("程序目录含未知目录或符号链接：{}".format(path))
        actual.update((Path(current) / name).relative_to(code_dir).as_posix() for name in names)
    if actual != expected.keys():
        raise _cfg.InstallError("程序文件缺失或含未知文件，请检查 {}。".format(code_dir))
    _verify_expected_tree_files(code_dir, expected, allow_modified_out)
    return quarantined


def change_paths(prefix, old_files, new_files):
    slots = [(prefix / _cfg.APP, Path(_cfg.APP.name))]
    launcher = _cfg.LAUNCHER.as_posix()
    if old_files is None or new_files is None or old_files[launcher] != new_files[launcher]:
        slots.append((prefix / _cfg.LAUNCHER, _cfg.LAUNCHER))
    slots.append((prefix / _cfg.RECEIPT, Path(_cfg.RECEIPT.name)))
    return slots


def check_slot(path, slot, files):
    if slot == Path(_cfg.APP.name):
        _pld.check_application(path, files)
    elif slot == Path(_cfg.RECEIPT.name):
        if _pld.read_receipt(path) != files:
            raise _cfg.InstallError("安装清单在操作期间发生变化：{}".format(path))
    else:
        _pld.check_file(path, files[_cfg.LAUNCHER.as_posix()])


def _transaction_unknown_entries(
    pending: Path,
    journal: _cfg._Journal,
    *,
    phase: str,
    prefix: Optional[Path] = None,
) -> _cfg._TreeInspection:
    expected_dirs: set[str] = set()
    expected_files: dict[str, Optional[str]] = {_cfg.JOURNAL: None}
    expected_receipts: dict[str, dict[str, str]] = {}
    old_files = journal.old_files
    new_files = journal.new_files
    launcher_key = _cfg.LAUNCHER.as_posix()
    if phase == "recovered":
        if old_files is not None:
            _add_expected_tree(
                Path(),
                old_files,
                include_launcher=True,
                expected_dirs=expected_dirs,
                expected_files=expected_files,
                expected_receipts=expected_receipts,
            )
        if new_files is not None:
            include_launcher = (
                journal.staged_launcher is None
                and (old_files is None or old_files[launcher_key] != new_files[launcher_key])
            )
            _add_expected_tree(
                Path("new"),
                new_files,
                include_launcher=include_launcher,
                expected_dirs=expected_dirs,
                expected_files=expected_files,
                expected_receipts=expected_receipts,
            )
        _allow_preserved_source_record(prefix, pending, expected_files)
    elif phase == "uninstalled":
        assert old_files is not None
        _add_expected_tree(
            Path(),
            old_files,
            include_launcher=True,
            expected_dirs=expected_dirs,
            expected_files=expected_files,
            expected_receipts=expected_receipts,
        )
    elif phase == "installed":
        expected_dirs.add("new")
        assert new_files is not None
        expected_dirs.add((Path("new") / "app").as_posix())
        rid = _pld._release_id_for_files(new_files)
        if rid is not None:
            expected_dirs.add((Path("new") / "app/releases").as_posix())
            expected_dirs.add((Path("new") / "app/releases" / rid).as_posix())
            expected_dirs.add((Path("new") / "app/releases" / rid / "daily_fortune").as_posix())
        else:
            expected_dirs.add((Path("new") / "app/daily_fortune").as_posix())
        expected_dirs.add((Path("new") / _cfg.LAUNCHER.parent).as_posix())
    else:
        raise AssertionError(f"unknown retire phase: {phase}")

    return _inspect_tree_entries(
        pending,
        expected_dirs=expected_dirs,
        expected_files=expected_files,
        expected_receipts=expected_receipts,
        expected_journal=journal.to_dict(),
        root_label=_cfg.TRANSACTION,
    )


def retire_change(
    prefix,
    pending,
    *,
    keep_backup=False,
    old_files: Optional[dict[str, str]] = None,
    new_files: Optional[dict[str, str]] = None,
    staged_launcher: Optional[str] = None,
    backup_launcher: Optional[str] = None,
    backup_id: Optional[str] = None,
    phase: Optional[str] = None,
    extra_unknown: tuple[str, ...] = (),
    conflict_delivery_id: Optional[str] = None,
):
    journal_obj = _cfg._Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )
    delivery_tx_id = (
        conflict_delivery_id
        if conflict_delivery_id is not None
        else _cnf._read_conflict_transaction_id(pending)
    )

    def bind_delivery(target: Path) -> None:
        if delivery_tx_id is not None:
            _cnf._bind_conflict_delivery_destination(prefix, target, delivery_tx_id)

    launcher_issue: Optional[str] = None
    if not keep_backup and phase in {"installed", "recovered"}:
        launcher_issue = _cleanup_staged_launcher(prefix, journal_obj, record_retry=True)
    inspection: Optional[_cfg._TreeInspection] = None
    unknown: list[str] = list(extra_unknown)
    if launcher_issue is not None:
        unknown.append(launcher_issue)
    if not keep_backup:
        if phase is None:
            unknown.append(_cfg.TRANSACTION)
        else:
            inspection = _transaction_unknown_entries(pending, journal_obj, phase=phase, prefix=prefix)
            unknown.extend(inspection.unknown)
    if not keep_backup and phase in {"installed", "uninstalled"}:
        committed = _mrk._CommittedAction(
            action=phase,
            files=new_files if phase == "installed" else None,
        )
        _mrk._write_committed_marker(prefix, committed, replace_existing=True)
    if keep_backup:
        if (
            old_files is not None
            and new_files is not None
            and old_files[_cfg.LAUNCHER.as_posix()] != new_files[_cfg.LAUNCHER.as_posix()]
        ):
            saved_launcher = pending / _cfg.LAUNCHER
            if not _pld._matches_expected_slot_file(saved_launcher, "launcher", old_files):
                raise _cfg.InstallError("备份目录缺少原启动器副本，已停止清理暂存启动器：{}".format(saved_launcher))
        launcher_issue = _cleanup_staged_launcher(
            prefix,
            journal_obj,
            record_retry=True,
            archive_old_on_commit=True,
        )
        if launcher_issue is not None:
            raise _cfg._ConcurrentModificationError(
                "暂存启动器或原启动器归档在更新提交前被外部修改，已中止更新并保留修改：{}".format(launcher_issue)
            )
        backup_name = f"{_cfg.BACKUP_PREFIX}{backup_id}" if backup_id is not None else (_cfg.BACKUP_PREFIX + uuid.uuid4().hex)
        destination = _fs.backup_directory(prefix) / backup_name
        bind_delivery(destination)
        _fs.rename_exclusive(pending, destination)
    elif unknown:
        destination = (
            _fs._move_to_preserved(prefix, pending, before_move=bind_delivery)
            if delivery_tx_id is not None
            else _fs._move_to_preserved(prefix, pending)
        )
        if phase == "uninstalled":
            extra_issue = _cleanup_staged_launcher(prefix, journal_obj, record_retry=True)
            if extra_issue is not None and extra_issue not in unknown:
                unknown.append(extra_issue)
        print(
            "恢复目录含未知或已改动文件（{}），已保留至：{}".format("、".join(unknown), destination),
            file=sys.stderr,
        )
    else:
        phase_tag = f"{phase}-" if phase in {"installed", "uninstalled", "recovered"} else ""
        destination = (prefix / _cfg.BASE) / f"{_cfg.CLEANUP_PREFIX}{phase_tag}{uuid.uuid4().hex}"
        # Moving the whole directory is the commit point. Cleanup can be interrupted
        # without leaving a half-written recovery record in the installation.
        bind_delivery(destination)
        _fs.rename_exclusive(pending, destination)
        if phase == "uninstalled":
            launcher_issue = _cleanup_staged_launcher(prefix, journal_obj, record_retry=True)
        assert inspection is not None
        leftovers = (
            _delete_verified_tree(destination, inspection, prefix=prefix)
            if launcher_issue is None
            else []
        )
        if launcher_issue is not None:
            leftovers = [launcher_issue]
        if leftovers or _cfg.exists(destination):
            detail = "、".join(leftovers) if leftovers else destination.name
            try:
                destination = (
                    _preserve_unverified_directory(
                        prefix,
                        destination,
                        "安装变更已完成，暂存目录部分内容未能清理（{}）".format(detail),
                        before_move=bind_delivery,
                    )
                    if delivery_tx_id is not None
                    else _preserve_unverified_directory(
                        prefix,
                        destination,
                        "安装变更已完成，暂存目录部分内容未能清理（{}）".format(detail),
                    )
                )
            except (OSError, _cfg.InstallError) as error:
                print("安装变更已完成，暂存目录清理失败：{}（{}）".format(destination, error), file=sys.stderr)
    if not keep_backup and phase == "installed":
        _mrk._remove_pending_install_marker(prefix)
    return destination


def _validate_slot(
    path: Path,
    slot: Path,
    files: dict[str, str],
    quarantine_root: Path,
    *,
    trusted_root: Path,
) -> None:
    _cfg.safe_parent_chain(trusted_root, path.parent if slot != Path(_cfg.APP.name) else path)
    if slot == Path(_cfg.APP.name):
        _quarantine_extra_app_entries(path, files, quarantine_root, trusted_root=trusted_root)
    else:
        check_slot(path, slot, files)


def _quarantine_extra_releases_entries(
    releases_dir: Path,
    keep_names: set[str],
    quarantine_root: Path,
    *,
    trusted_root: Path,
) -> bool:
    return _quarantine_extra_dir_entries(
        releases_dir,
        keep_names,
        quarantine_root,
        Path("releases"),
        trusted_root=trusted_root,
    )
