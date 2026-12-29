"""Atomic pending-install and committed-action markers and base checks."""
from contextlib import suppress
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
from typing import Optional
import uuid

from . import config as _cfg
from . import fs_ops as _fs
from . import payloads as _pld


@dataclass(frozen=True)
class _CommittedAction:
    action: str
    files: Optional[dict[str, str]] = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"schema": 1, "action": self.action}
        if self.files is not None:
            data["files"] = _pld.checked_hashes(self.files)
        return data


def _write_atomic_marker(
    path: Path,
    payload: dict[str, object],
    *,
    replace_existing: bool = False,
) -> None:
    content = _cfg._encode_marker(payload)
    tmp = path.parent / f"{_cfg.MARKER_TMP_PREFIX}{uuid.uuid4().hex}"
    try:
        _cfg.write_new(tmp, content, 0o600, sync=True)
        if replace_existing:
            os.replace(tmp, path)
        else:
            _fs._rename_no_replace(tmp, path)
        _fs._fsync_dir_required(path.parent)
    finally:
        with suppress(OSError):
            if _cfg.exists(tmp):
                info = tmp.lstat()
                if stat.S_ISREG(info.st_mode) and not _cfg.reparse_point(info):
                    tmp.unlink()


def _read_marker_temp_bytes(path: Path) -> tuple[os.stat_result, bytes]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        fd_info = os.fstat(fd)
        if not stat.S_ISREG(fd_info.st_mode) or _cfg.reparse_point(fd_info):
            raise _cfg.InstallError("临时标记文件不是普通文件或为符号链接，已停止：{}".format(path))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as stream:
        return fd_info, stream.read(65537)


def _candidate_marker_payloads(prefix: Path) -> list[bytes]:
    candidates: list[bytes] = []
    seen: set[bytes] = set()

    def add_bytes(payload: dict[str, object]) -> None:
        encoded = _cfg._encode_marker(payload)
        if encoded not in seen:
            seen.add(encoded)
            candidates.append(encoded)

    def add_installed_variants(files: dict[str, str]) -> None:
        add_bytes(_CommittedAction(action="installed", files=files).to_dict())
        sorted_files = dict(sorted(files.items()))
        add_bytes(_CommittedAction(action="installed", files=sorted_files).to_dict())
        launcher_key = _cfg.LAUNCHER.as_posix()
        main_key = (_cfg.APP / "main.py").as_posix()
        if launcher_key in sorted_files:
            launcher_last = {k: v for k, v in sorted_files.items() if k != launcher_key}
            launcher_last[launcher_key] = sorted_files[launcher_key]
            add_bytes(_CommittedAction(action="installed", files=launcher_last).to_dict())
        if main_key in sorted_files:
            install_order: dict[str, str] = {main_key: sorted_files[main_key]}
            for key, value in sorted_files.items():
                if key not in {main_key, launcher_key}:
                    install_order[key] = value
            if launcher_key in sorted_files:
                install_order[launcher_key] = sorted_files[launcher_key]
            add_bytes(_CommittedAction(action="installed", files=install_order).to_dict())

    add_bytes(_cfg.PENDING_INSTALL_PAYLOAD)
    add_bytes(_CommittedAction(action="uninstalled").to_dict())
    add_bytes(_CommittedAction(action="installed").to_dict())

    with suppress(OSError, _cfg.InstallError, UnicodeError):
        add_installed_variants(_pld._expected_install_files(prefix))
    with suppress(OSError, _cfg.InstallError, UnicodeError):
        committed = _read_committed_marker(prefix)
        if committed is not None and committed.files is not None:
            add_installed_variants(committed.files)
    if _cfg.exists(prefix / _cfg.RECEIPT):
        with suppress(OSError, _cfg.InstallError, UnicodeError):
            add_installed_variants(_pld.read_receipt(prefix / _cfg.RECEIPT))

    base = prefix / _cfg.BASE
    if _cfg.exists(base):
        with suppress(OSError, _cfg.InstallError, UnicodeError):
            _cfg.safe_parent_chain(prefix, base)
            base_info = base.lstat()
            if stat.S_ISDIR(base_info.st_mode) and not _cfg.reparse_point(base_info):
                tx_dirs: list[Path] = [base / _cfg.TRANSACTION, base / _cfg.STAGING]
                for entry in base.iterdir():
                    if _cfg.CLEANUP_UUID_NAME.fullmatch(entry.name):
                        tx_dirs.append(entry)
                for directory in tx_dirs:
                    if not _cfg.exists(directory):
                        continue
                    with suppress(OSError, _cfg.InstallError, UnicodeError):
                        info = directory.lstat()
                        if stat.S_ISDIR(info.st_mode) and not _cfg.reparse_point(info):
                            journal = _pld._parse_journal(directory)
                            if journal.new_files is not None:
                                add_installed_variants(journal.new_files)
    return candidates


def _is_disposable_marker_temp(prefix: Path, raw: bytes) -> bool:
    if not raw:
        return True
    if len(raw) > 65536:
        return False
    return any(candidate.startswith(raw) for candidate in _candidate_marker_payloads(prefix))


def _is_valid_pending_install_marker(path: Path) -> bool:
    try:
        if not _cfg.regular(path):
            return False
        data = _cfg.read_json(path, "待续安装标记")
    except (OSError, _cfg.InstallError, UnicodeError):
        return False
    return isinstance(data, dict) and data == _cfg.PENDING_INSTALL_PAYLOAD and type(data.get("schema")) is int


def _has_pending_install_marker(prefix: Path) -> bool:
    base = prefix / _cfg.BASE
    if not _cfg.exists(base):
        return False
    _cfg.safe_parent_chain(prefix, base)
    return _is_valid_pending_install_marker(base / _cfg.PENDING_INSTALL_MARKER)


def _ensure_pending_install_marker(prefix: Path) -> None:
    base = prefix / _cfg.BASE
    _cfg.safe_parent_chain(prefix, base)
    if not _cfg.exists(base):
        base.mkdir(parents=True, exist_ok=True)
    marker = base / _cfg.PENDING_INSTALL_MARKER
    if _cfg.exists(marker):
        if not _is_valid_pending_install_marker(marker):
            raise _cfg.InstallError("待续安装标记无效或为符号链接，已停止：{}".format(marker))
        return
    _write_atomic_marker(marker, _cfg.PENDING_INSTALL_PAYLOAD)


def _parse_committed_object(data: object) -> _CommittedAction:
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data.get("schema") != 1:
        raise _cfg.InstallError("提交记录格式不受支持。")
    action = data.get("action")
    if action == "installed":
        if not ({"schema", "action"} <= set(data) <= {"schema", "action", "files"}):
            raise _cfg.InstallError("提交记录格式不受支持。")
        files: Optional[dict[str, str]] = None
        if "files" in data:
            if data["files"] is None:
                raise _cfg.InstallError("提交记录格式不受支持。")
            files = _pld.checked_hashes(data["files"])
        return _CommittedAction(action="installed", files=files)
    if action == "uninstalled":
        if set(data) != {"schema", "action"}:
            raise _cfg.InstallError("提交记录格式不受支持。")
        return _CommittedAction(action="uninstalled")
    raise _cfg.InstallError("提交记录格式不受支持。")


def _read_committed_marker(prefix: Path) -> Optional[_CommittedAction]:
    base = prefix / _cfg.BASE
    if not _cfg.exists(base):
        return None
    marker = base / _cfg.COMMITTED_MARKER
    if not _cfg.exists(marker):
        return None
    _cfg.safe_parent_chain(prefix, base)
    if not _cfg.regular(marker):
        raise _cfg.InstallError("提交记录不是普通文件或为符号链接，已停止：{}".format(marker))
    return _parse_committed_object(_cfg.read_json(marker, "提交记录"))


def _is_valid_committed_marker(path: Path) -> bool:
    try:
        if not _cfg.regular(path):
            return False
        _parse_committed_object(_cfg.read_json(path, "提交记录"))
    except (OSError, _cfg.InstallError, UnicodeError):
        return False
    return True


def _write_committed_marker(
    prefix: Path,
    committed: _CommittedAction,
    *,
    replace_existing: bool = False,
) -> None:
    base = prefix / _cfg.BASE
    _cfg.safe_parent_chain(prefix, base)
    if not _cfg.exists(base):
        base.mkdir(parents=True, exist_ok=True)
    marker = base / _cfg.COMMITTED_MARKER
    marker_exists = _cfg.exists(marker)
    if marker_exists:
        if not _is_valid_committed_marker(marker):
            raise _cfg.InstallError("提交记录无效或为符号链接，已停止：{}".format(marker))
        if not replace_existing:
            return
    _write_atomic_marker(marker, committed.to_dict(), replace_existing=replace_existing and marker_exists)


def _remove_owned_file(path: Path) -> None:
    """Remove a verified file that belongs to the installer alone.

    The quarantine used for user-editable files can leave its directory behind
    when interrupted. Inside the installation directory that leftover would
    make every later run stop, so these files are unlinked in one step.
    """
    path.unlink()
    _fs._fsync_dir_required(path.parent)


def _remove_verified_json_marker(
    prefix: Path,
    filename: str,
    expected_payload: dict[str, object],
    label: str,
) -> None:
    base = prefix / _cfg.BASE
    marker = base / filename
    if not _cfg.exists(marker):
        return
    _cfg.safe_parent_chain(prefix, base)
    if _cfg.read_json(marker, label) != expected_payload:
        raise _cfg.InstallError("{}校验失败或无法清理：{}".format(label, marker))
    try:
        _remove_owned_file(marker)
    except OSError as error:
        raise _cfg.InstallError("{}校验失败或无法清理：{}（{}）".format(label, marker, error)) from error


def _remove_pending_install_marker(prefix: Path) -> None:
    _remove_verified_json_marker(prefix, _cfg.PENDING_INSTALL_MARKER, _cfg.PENDING_INSTALL_PAYLOAD, "待续安装标记")


def _remove_committed_marker(prefix: Path) -> None:
    committed = _read_committed_marker(prefix)
    if committed is None:
        return
    _remove_verified_json_marker(prefix, _cfg.COMMITTED_MARKER, committed.to_dict(), "提交记录")


def _has_uncommitted_initial_install(prefix: Path) -> bool:
    base = prefix / _cfg.BASE
    if not _cfg.exists(base):
        return False
    _cfg.safe_parent_chain(prefix, base)
    try:
        base_info = base.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(base_info.st_mode) or _cfg.reparse_point(base_info):
        return False
    pending = base / _cfg.TRANSACTION
    if _cfg.exists(pending):
        try:
            journal = _pld._parse_journal(pending)
            if journal.old_files is None and journal.new_files is not None:
                return True
        except (OSError, _cfg.InstallError, UnicodeError):
            pass
    staging = base / _cfg.STAGING
    if _cfg.exists(staging):
        try:
            staging_info = staging.lstat()
            if stat.S_ISDIR(staging_info.st_mode) and not _cfg.reparse_point(staging_info):
                journal = _pld._parse_journal(staging)
                if journal.old_files is None and journal.new_files is not None:
                    return True
        except (OSError, _cfg.InstallError, UnicodeError):
            pass
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not _cfg.INIT_INSTALL_NAME.fullmatch(entry.name):
            continue
        try:
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode) and not _cfg.reparse_point(info):
                return True
        except OSError:
            continue
    return False


def check_base(prefix, *, allow_committed: bool = False):
    base = prefix / _cfg.BASE
    _cfg.safe_parent_chain(prefix, base)
    if base.exists():
        allowed = (
            {"state", _cfg.PRESERVED_DIR, "bin", _cfg.LOCK_NAME, _cfg.BACKUPS, _cfg.BIN_BACKUPS_DIR, _cfg.BIN_PRESERVED_DIR}
            if _cfg.WINDOWS
            else {"state", _cfg.PRESERVED_DIR}
        )
        if _is_valid_pending_install_marker(base / _cfg.PENDING_INSTALL_MARKER):
            allowed.add(_cfg.PENDING_INSTALL_MARKER)
        if allow_committed and _is_valid_committed_marker(base / _cfg.COMMITTED_MARKER):
            allowed.add(_cfg.COMMITTED_MARKER)
        unknown = {p.name for p in base.iterdir()} - allowed
        if unknown:
            raise _cfg.InstallError("安装目录已有文件，拒绝覆盖：{}（{}）".format(base, "、".join(sorted(unknown))))
        if _cfg.exists(base / _cfg.PRESERVED_DIR):
            _cfg.safe_parent_chain(prefix, base / _cfg.PRESERVED_DIR)
    state = prefix / _cfg.STATE
    _cfg.safe_parent_chain(prefix, state)


def check_install_target(prefix):
    conflict = shutil.which(_cfg.COMMAND)
    if conflict:
        raise _cfg.InstallError("PATH 已有同名命令，拒绝覆盖或遮蔽：{}".format(conflict))
    check_base(prefix)
    _cfg.safe_parent_chain(prefix, prefix / "bin")
    if _cfg.exists(prefix / _cfg.LAUNCHER):
        raise _cfg.InstallError("命令文件已存在，拒绝覆盖：{}".format(prefix / _cfg.LAUNCHER))


def check_installation(
    prefix,
    *,
    removing=False,
    allow_pending=False,
    allow_markers=False,
    allow_staging=False,
):
    base = prefix / _cfg.BASE
    _cfg.safe_parent_chain(prefix, base)
    if _cfg.exists(base / _cfg.PRESERVED_DIR):
        _cfg.safe_parent_chain(prefix, base / _cfg.PRESERVED_DIR)
    try:
        files = _pld.read_receipt(prefix / _cfg.RECEIPT)
    except _cfg.InstallError as error:
        if _cfg.exists(prefix / _cfg.APP):
            raise _cfg._DamagedInstallation(str(error)) from error
        raise
    allowed = {"app", "state", _cfg.PRESERVED_DIR, "receipt.json"}
    if _cfg.WINDOWS:
        allowed.update({"bin", _cfg.LOCK_NAME, _cfg.BACKUPS, _cfg.BIN_BACKUPS_DIR, _cfg.BIN_PRESERVED_DIR})
    if allow_pending:
        allowed.add(_cfg.TRANSACTION)
    if allow_pending or allow_markers:
        if _is_valid_pending_install_marker(base / _cfg.PENDING_INSTALL_MARKER):
            allowed.add(_cfg.PENDING_INSTALL_MARKER)
        if _is_valid_committed_marker(base / _cfg.COMMITTED_MARKER):
            allowed.add(_cfg.COMMITTED_MARKER)
    if allow_staging:
        allowed.add(_cfg.STAGING)
    if not removing:
        for entry in base.iterdir():
            if entry.name.startswith(_cfg.BIN_CLEANUP_PREFIX) and _pld._parse_bin_cleanup_record(entry) is not None:
                allowed.add(entry.name)
    unknown = set(p.name for p in base.iterdir()) - allowed
    if unknown:
        raise _cfg._DamagedInstallation("安装目录含未知文件：{}".format("、".join(sorted(unknown))))
    _cfg.safe_parent_chain(prefix, prefix / _cfg.STATE)
    launcher = prefix / _cfg.LAUNCHER
    _cfg.safe_parent_chain(prefix, launcher.parent)
    if removing:
        # Verify write and search permission for every unlink/rmdir parent
        # before removing the first file.
        removal_parents = {prefix / Path(relative).parent for relative in files}
        removal_parents.update({base, prefix / _cfg.APP})
        if _pld._release_id_for_files(files) is not None:
            removal_parents.add(prefix / _cfg.APP / "releases")
        for parent in sorted(removal_parents):
            _cfg.safe_parent_chain(prefix, parent)
            if not os.access(parent, os.W_OK | os.X_OK):
                raise _cfg.InstallError("卸载所需目录不存在或缺少写入、执行权限，尚未删除文件：{}".format(parent))
    _pld.check_application(prefix / _cfg.APP, files)
    _pld.check_file(launcher, files[_cfg.LAUNCHER.as_posix()])
    if removing:
        for path in removal_parents | {prefix / _cfg.RECEIPT, *(prefix / relative for relative in files)}:
            _pld.check_removable(path)
    return files
