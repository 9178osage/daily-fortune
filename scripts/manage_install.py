#!/usr/bin/env python3
"""Install, update, and remove the offline CLI using verified receipts."""
import sys

if sys.version_info < (3, 11):
    print("需要 Python 3.11 或更新版本：https://www.python.org/downloads/", file=sys.stderr)
    sys.exit(1)

import argparse
from contextlib import contextmanager, suppress
import ctypes
from dataclasses import dataclass
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from typing import BinaryIO, Callable, Optional
import uuid
from ctypes import wintypes

WINDOWS = sys.platform == "win32"
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

COMMAND = "daily-fortune" if WINDOWS else "今日运势"
BASE = Path() if WINDOWS else Path("share/daily-fortune")
APP = BASE / "app"
STATE = BASE / "state"
RECEIPT = BASE / "receipt.json"
LAUNCHER = Path("bin") / (COMMAND + ".cmd" if WINDOWS else COMMAND)
LOCK_NAME = ".install.lock"
LOCK_WAIT_SECONDS = 60
BACKUPS = "backups"
PRESERVED_DIR = "preserved"
BACKUP_PREFIX = "daily-fortune-backup-"
BACKUPS_KEPT = 3
PRESERVED_PREFIX = "daily-fortune-preserved-"
BIN_BACKUPS_DIR = ".daily-fortune-backups"
BIN_PRESERVED_DIR = ".daily-fortune-preserved"
UNLINK_PRESERVED_PREFIX = "daily-fortune-unlink-preserved-"
UNLINK_PRESERVED_NOTICE = ".path-notice.json"
PRESERVED_SOURCE_RECORD = ".preserved-source-archive.json"
PRESERVED_SOURCE_TEMP_RECORD = PRESERVED_SOURCE_RECORD + ".tmp"
EXTERNAL_PRESERVED_RECORD = ".external-preserved-archives.json"
EXTERNAL_PRESERVED_TEMP_RECORD = EXTERNAL_PRESERVED_RECORD + ".tmp"
HISTORICAL_EXTERNAL_PRESERVED_RECORD = ".historical-preserved-archives.json"
HISTORICAL_EXTERNAL_PRESERVED_TEMP_RECORD = HISTORICAL_EXTERNAL_PRESERVED_RECORD + ".tmp"
HISTORICAL_EXTERNAL_PENDING_RECORD = ".historical-preserved-pending.json"
HISTORICAL_EXTERNAL_PENDING_TEMP_RECORD = HISTORICAL_EXTERNAL_PENDING_RECORD + ".tmp"
HISTORICAL_EXTERNAL_REPORTED_RECORD = ".historical-preserved-reported.json"
HISTORICAL_EXTERNAL_REPORTED_TEMP_RECORD = HISTORICAL_EXTERNAL_REPORTED_RECORD + ".tmp"
CONFLICT_DELIVERY_PENDING_RECORD = ".daily-fortune-conflict-delivery-pending.json"
CONFLICT_DELIVERY_PENDING_TEMP_RECORD = CONFLICT_DELIVERY_PENDING_RECORD + ".tmp"
CONFLICT_DELIVERY_REPORTED_RECORD = ".daily-fortune-conflict-delivery-reported.json"
CONFLICT_DELIVERY_REPORTED_TEMP_RECORD = CONFLICT_DELIVERY_REPORTED_RECORD + ".tmp"
CONFLICT_DELIVERY_TX_RECORD = ".conflict-transaction-id"
CONFLICT_DELIVERY_TX_TEMP_RECORD = CONFLICT_DELIVERY_TX_RECORD + ".tmp"
_CONFLICT_METADATA_RECORDS: frozenset[str] = frozenset(
    {
        EXTERNAL_PRESERVED_RECORD,
        EXTERNAL_PRESERVED_TEMP_RECORD,
        HISTORICAL_EXTERNAL_PRESERVED_RECORD,
        HISTORICAL_EXTERNAL_PRESERVED_TEMP_RECORD,
        HISTORICAL_EXTERNAL_PENDING_RECORD,
        HISTORICAL_EXTERNAL_PENDING_TEMP_RECORD,
        HISTORICAL_EXTERNAL_REPORTED_RECORD,
        HISTORICAL_EXTERNAL_REPORTED_TEMP_RECORD,
        CONFLICT_DELIVERY_TX_RECORD,
        CONFLICT_DELIVERY_TX_TEMP_RECORD,
    }
)
CONFLICT_ROLES = frozenset(
    {"current_edit", "preserved_edit", "original_reference", "current_reference", "unknown"}
)
CLEANUP_PREFIX = ".daily-fortune-cleanup-"
INIT_PREFIX = ".daily-fortune-init-"
STAGED_LAUNCHER_PREFIX = ".daily-fortune-launcher-"
BIN_CLEANUP_PREFIX = ".daily-fortune-bin-cleanup-"
PENDING_INSTALL_MARKER = ".daily-fortune-pending-install"
PENDING_INSTALL_PAYLOAD: dict[str, object] = {"schema": 1, "action": "install"}
COMMITTED_MARKER = ".daily-fortune-committed"
MARKER_TMP_PREFIX = ".daily-fortune-marker-"
TRANSACTION = ".daily-fortune-transaction"
STAGING = ".daily-fortune-staging"
JOURNAL = "journal.json"
# Written by Finder or Explorer whenever someone opens the folder.
OS_METADATA_NAMES = (".DS_Store", "Thumbs.db", "desktop.ini")
HEX32_NAME = re.compile(r"[0-9a-f]{32}\Z")
PRESERVED_UUID_NAME = re.compile(re.escape(PRESERVED_PREFIX) + r"[0-9a-f]{32}\Z")
BACKUP_UUID_NAME = re.compile(re.escape(BACKUP_PREFIX) + r"(?P<id>[0-9a-f]{32})\Z")
UNLINK_PRESERVED_UUID_NAME = re.compile(
    re.escape(UNLINK_PRESERVED_PREFIX) + r"[0-9a-f]{32}\Z"
)
CLEANUP_UUID_NAME = re.compile(
    re.escape(CLEANUP_PREFIX) + r"(?:(?P<phase>installed|uninstalled|recovered)-)?[0-9a-f]{32}\Z"
)
INIT_INSTALL_NAME = re.compile(re.escape(INIT_PREFIX) + r"install-[0-9a-f]{32}\Z")
INIT_CHANGE_NAME = re.compile(re.escape(INIT_PREFIX) + r"change-[0-9a-f]{32}\Z")
STAGED_LAUNCHER_NAME = re.compile(re.escape(STAGED_LAUNCHER_PREFIX) + r"[0-9a-f]{32}\Z")
BIN_CLEANUP_NAME = re.compile(re.escape(BIN_CLEANUP_PREFIX) + r"[0-9a-f]{32}\Z")
MARKER_TMP_NAME = re.compile(re.escape(MARKER_TMP_PREFIX) + r"[0-9a-f]{32}\Z")
EVACUATE_APP_NAME = re.compile(r"\.evacuate-[0-9a-f]{32}-app\Z")
INSTALL_SCRIPT = ".\\install.ps1" if WINDOWS else "./install.sh"
REQUIRED_MODULES = (
    "__init__", "_state", "_windows", "cli", "compact", "content", "draw_memory", "engine",
    "followup", "identity", "render",
)


def _legacy_package_re() -> re.Pattern[str]:
    return re.compile(re.escape((APP / "daily_fortune").as_posix()) + r"/[A-Za-z_][A-Za-z_0-9]*\.py\Z")


def _has_flat_package(files: dict[str, str]) -> bool:
    return (APP / "daily_fortune/__init__.py").as_posix() in files


def _release_main_re() -> re.Pattern[str]:
    return re.compile(re.escape((APP / "releases").as_posix()) + r"/(?P<rid>v-[0-9a-f]{16})/main\.py\Z")


def _release_package_re() -> re.Pattern[str]:
    return re.compile(
        re.escape((APP / "releases").as_posix())
        + r"/(?P<rid>v-[0-9a-f]{16})/daily_fortune/[A-Za-z_][A-Za-z_0-9]*\.py\Z"
    )


def _release_id_for_files(files: dict[str, str]) -> Optional[str]:
    main_re = _release_main_re()
    pkg_re = _release_package_re()
    release_ids: set[str] = set()
    for relative in files:
        match = main_re.fullmatch(relative) or pkg_re.fullmatch(relative)
        if match is not None:
            release_ids.add(match.group("rid"))
    if not release_ids:
        return None
    if len(release_ids) != 1:
        raise InstallError("安装清单格式不受支持。")
    return next(iter(release_ids))


def _code_dir_relative(files: dict[str, str]) -> Path:
    rid = _release_id_for_files(files)
    return Path("daily_fortune") if rid is None else Path("releases") / rid


def _release_id(source_payloads: dict[str, bytes]) -> str:
    hasher = hashlib.sha256()
    for relative in sorted(source_payloads):
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(digest(source_payloads[relative]).encode("ascii"))
        hasher.update(b"\n")
    return f"v-{hasher.hexdigest()[:16]}"


def _trampoline_bytes() -> bytes:
    script = (
        "#!/usr/bin/env python3\n"
        '"""Versioned entry point dispatcher."""\n'
        "\n"
        "import json\n"
        "from pathlib import Path\n"
        "import re\n"
        "import runpy\n"
        "import stat\n"
        "import sys\n"
        "\n"
        "if sys.version_info < (3, 11):\n"
        '    raise SystemExit("今日运势需要 Python 3.11 或更新版本。")\n'
        "\n"
        "sys.dont_write_bytecode = True\n"
        "VERSIONED_DISPATCHER = 1\n"
        r'_RELEASE_MAIN_RE = re.compile(r"(?:share/daily-fortune/)?app/releases/(?P<rid>v-[0-9a-f]{16})/main\.py\Z")'
        + "\n"
        + r'_RELEASE_DIR_RE = re.compile(r"v-[0-9a-f]{16}\Z")'
        + "\n"
        "\n"
        "\n"
        "def _regular(path: Path) -> bool:\n"
        "    try:\n"
        "        info = path.lstat()\n"
        "        return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)\n"
        "    except OSError:\n"
        "        return False\n"
        "\n"
        "\n"
        "def _regular_dir(path: Path) -> bool:\n"
        "    try:\n"
        "        info = path.lstat()\n"
        "        return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)\n"
        "    except OSError:\n"
        "        return False\n"
        "\n"
        "\n"
        "def _read_receipt(base_dir: Path) -> dict:\n"
        '    receipt = base_dir / "receipt.json"\n'
        "    if not _regular(receipt):\n"
        "        return {}\n"
        "    try:\n"
        '        data = json.loads(receipt.read_text(encoding="utf-8"))\n'
        "    except (OSError, UnicodeDecodeError, json.JSONDecodeError):\n"
        "        return {}\n"
        "    return data if isinstance(data, dict) else {}\n"
        "\n"
        "\n"
        "def _receipt_release_id(base_dir: Path) -> str | None:\n"
        '    files = _read_receipt(base_dir).get("files")\n'
        "    if not isinstance(files, dict):\n"
        "        return None\n"
        "    rids = {\n"
        '        match.group("rid")\n'
        "        for key in files\n"
        "        if isinstance(key, str) and (match := _RELEASE_MAIN_RE.fullmatch(key)) is not None\n"
        "    }\n"
        "    if len(rids) != 1:\n"
        "        return None\n"
        "    return next(iter(rids))\n"
        "\n"
        "\n"
        "def _candidate_targets(app_dir: Path) -> list[Path]:\n"
        '    releases_dir = app_dir / "releases"\n'
        "    if not _regular_dir(releases_dir):\n"
        "        return []\n"
        "    candidates: list[Path] = []\n"
        "    seen: set[Path] = set()\n"
        "    rid = _receipt_release_id(app_dir.parent)\n"
        "    if rid is not None and _regular_dir(releases_dir / rid):\n"
        '        preferred = releases_dir / rid / "main.py"\n'
        "        if _regular(preferred):\n"
        "            candidates.append(preferred)\n"
        "            seen.add(preferred)\n"
        "    try:\n"
        "        entries = list(releases_dir.iterdir())\n"
        "    except OSError:\n"
        "        return candidates\n"
        "    ranked: list[tuple[int, str, Path]] = []\n"
        "    for entry in entries:\n"
        "        if _RELEASE_DIR_RE.fullmatch(entry.name) is None or not _regular_dir(entry):\n"
        "            continue\n"
        "        try:\n"
        "            info = entry.lstat()\n"
        "        except OSError:\n"
        "            continue\n"
        '        target = entry / "main.py"\n'
        "        if target in seen or not _regular(target):\n"
        "            continue\n"
        "        ranked.append((info.st_mtime_ns, entry.name, target))\n"
        "    ranked.sort(reverse=True)\n"
        "    candidates.extend(target for _, _, target in ranked)\n"
        "    return candidates\n"
        "\n"
        "\n"
        "def _run_restored_flat(app_dir: Path) -> None:\n"
        "    # This dispatcher may already be in memory when a migration rolls back.\n"
        "    # A versioned receipt must never fall through to the retained package.\n"
        "    import hashlib\n"
        "    receipt = _read_receipt(app_dir.parent)\n"
        '    files = receipt.get("files")\n'
        '    if receipt.get("schema") != 1 or not isinstance(files, dict):\n'
        "        return\n"
        "    if any(_RELEASE_MAIN_RE.fullmatch(key) for key in files):\n"
        "        return\n"
        '    package = app_dir / "daily_fortune"\n'
        '    prefix = "app/daily_fortune/" if sys.platform == "win32" else "share/daily-fortune/app/daily_fortune/"\n'
        "    expected = {k[len(prefix):]: v for k, v in files.items() if k.startswith(prefix)}\n"
        '    if not _regular_dir(package) or not {"__init__.py", "cli.py"}.issubset(expected):\n'
        "        return\n"
        "    try:\n"
        "        paths = list(package.iterdir())\n"
        "        if {p.name for p in paths} != expected.keys():\n"
        "            return\n"
        "        for path in paths:\n"
        "            if not _regular(path) or hashlib.sha256(path.read_bytes()).hexdigest() != expected[path.name]:\n"
        "                return\n"
        "    except OSError:\n"
        "        return\n"
        "    sys.path.insert(0, str(app_dir))\n"
        "    try:\n"
        "        from daily_fortune.cli import main\n"
        "    finally:\n"
        "        sys.path.pop(0)\n"
        "    raise SystemExit(main())\n"
        "\n"
        "\n"
        "def _dispatch() -> None:\n"
        "    app_dir = Path(__file__).resolve().parent\n"
        "    last_error: FileNotFoundError | None = None\n"
        "    for _ in range(3):\n"
        "        targets = _candidate_targets(app_dir)\n"
        "        if not targets:\n"
        "            break\n"
        "        for target in targets:\n"
        "            try:\n"
        '                runpy.run_path(str(target), run_name="__main__")\n'
        "                return\n"
        "            except FileNotFoundError as error:\n"
        '                if "daily_fortune" in sys.modules:\n'
        "                    raise\n"
        "                last_error = error\n"
        "                break\n"
        "    _run_restored_flat(app_dir)\n"
        "    if last_error is not None:\n"
        "        raise last_error\n"
        '    raise FileNotFoundError(str(app_dir / "releases"))\n'
        "\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    try:\n"
        "        _dispatch()\n"
        "    except (FileNotFoundError, ModuleNotFoundError) as error:\n"
        '        command = ".\\\\update.ps1 -Repair" if sys.platform == "win32" else "sh update.sh --repair"\n'
        '        raise SystemExit(f"今日运势：程序文件缺失或不完整（{error}）。请在源码目录运行 {command} 修复。")\n'
    )
    return script.encode("utf-8")


class InstallError(Exception):
    pass


class _DamagedInstallation(InstallError):
    """The installation can no longer be verified or recovered as it is."""


def _error_text(error: BaseException) -> str:
    # Ctrl-C carries no message, and exception instances are always truthy.
    return str(error) or ("操作被中断" if isinstance(error, KeyboardInterrupt) else type(error).__name__)


def exists(path):
    return os.path.lexists(str(path))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def regular(path):
    """lstat intentionally refuses links, devices, and dangling links."""
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and not reparse_point(info)
    except FileNotFoundError:
        return False


def reparse_point(info):
    # Windows junctions and other name substitutions need not be symlinks.
    return (
        sys.platform == "win32"
        and bool(
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        )
    )


def safe_parent_chain(prefix, path):
    """The chosen prefix is canonical; nothing below it may be a symlink."""
    relative = path.relative_to(prefix)
    current = prefix
    for part in relative.parts:
        current = current / part
        if exists(current):
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
                raise InstallError("目录不是普通目录或为符号链接，已停止：{}".format(current))


def make_dir(prefix, path, made, mode=0o755):
    safe_parent_chain(prefix, path)
    missing = []
    current = path
    while not exists(current):
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=mode if directory == path else 0o755)
        made.append(directory)


def write_new(path, content, mode, *, sync=False):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, mode)
    try:
        created = os.fstat(fd)
    except BaseException:
        os.close(fd)
        raise
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            if sys.platform != "win32":
                os.fchmod(stream.fileno(), mode)
            if sync:
                os.fsync(stream.fileno())
    except (OSError, KeyboardInterrupt):
        # A failed write may have left a partial file before it was receipted.
        if exists(path) and path.lstat().st_ino == created.st_ino:
            path.unlink()
        raise


def prefix_path(value):
    # Canonicalize the user-chosen root once; receipt paths stay strictly relative.
    raw = os.fspath(value)
    if not raw.strip():
        raise InstallError("安装根目录不能为空。")
    if raw.startswith("~") and raw != "~" and not raw.startswith(("~/", "~\\")):
        raise InstallError("无法解析安装根目录：不支持指定其他用户的主目录。")
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError) as error:
        raise InstallError("无法解析安装根目录：{}".format(error)) from error


@dataclass(frozen=True)
class _CommittedAction:
    action: str
    files: Optional[dict[str, str]] = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"schema": 1, "action": self.action}
        if self.files is not None:
            data["files"] = checked_hashes(self.files)
        return data


def _encode_marker(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _write_atomic_marker(
    path: Path,
    payload: dict[str, object],
    *,
    replace_existing: bool = False,
) -> None:
    content = _encode_marker(payload)
    tmp = path.parent / f"{MARKER_TMP_PREFIX}{uuid.uuid4().hex}"
    try:
        write_new(tmp, content, 0o600, sync=True)
        if replace_existing:
            os.replace(tmp, path)
        else:
            _rename_no_replace(tmp, path)
        _fsync_dir_required(path.parent)
    finally:
        with suppress(OSError):
            if exists(tmp):
                info = tmp.lstat()
                if stat.S_ISREG(info.st_mode) and not reparse_point(info):
                    tmp.unlink()


def _read_marker_temp_bytes(path: Path) -> tuple[os.stat_result, bytes]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        fd_info = os.fstat(fd)
        if not stat.S_ISREG(fd_info.st_mode) or reparse_point(fd_info):
            raise InstallError("临时标记文件不是普通文件或为符号链接，已停止：{}".format(path))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as stream:
        return fd_info, stream.read(65537)


def _candidate_marker_payloads(prefix: Path) -> list[bytes]:
    candidates: list[bytes] = []
    seen: set[bytes] = set()

    def add_bytes(payload: dict[str, object]) -> None:
        encoded = _encode_marker(payload)
        if encoded not in seen:
            seen.add(encoded)
            candidates.append(encoded)

    def add_installed_variants(files: dict[str, str]) -> None:
        add_bytes(_CommittedAction(action="installed", files=files).to_dict())
        sorted_files = dict(sorted(files.items()))
        add_bytes(_CommittedAction(action="installed", files=sorted_files).to_dict())
        launcher_key = LAUNCHER.as_posix()
        main_key = (APP / "main.py").as_posix()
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

    add_bytes(PENDING_INSTALL_PAYLOAD)
    add_bytes(_CommittedAction(action="uninstalled").to_dict())
    add_bytes(_CommittedAction(action="installed").to_dict())

    with suppress(OSError, InstallError, UnicodeError):
        add_installed_variants(_expected_install_files(prefix))
    with suppress(OSError, InstallError, UnicodeError):
        committed = _read_committed_marker(prefix)
        if committed is not None and committed.files is not None:
            add_installed_variants(committed.files)
    if exists(prefix / RECEIPT):
        with suppress(OSError, InstallError, UnicodeError):
            add_installed_variants(read_receipt(prefix / RECEIPT))

    base = prefix / BASE
    if exists(base):
        with suppress(OSError, InstallError, UnicodeError):
            safe_parent_chain(prefix, base)
            base_info = base.lstat()
            if stat.S_ISDIR(base_info.st_mode) and not reparse_point(base_info):
                tx_dirs: list[Path] = [base / TRANSACTION, base / STAGING]
                for entry in base.iterdir():
                    if CLEANUP_UUID_NAME.fullmatch(entry.name):
                        tx_dirs.append(entry)
                for directory in tx_dirs:
                    if not exists(directory):
                        continue
                    with suppress(OSError, InstallError, UnicodeError):
                        info = directory.lstat()
                        if stat.S_ISDIR(info.st_mode) and not reparse_point(info):
                            journal = _parse_journal(directory)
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
        if not regular(path):
            return False
        data = read_json(path, "待续安装标记")
    except (OSError, InstallError, UnicodeError):
        return False
    return isinstance(data, dict) and data == PENDING_INSTALL_PAYLOAD and type(data.get("schema")) is int


def _has_pending_install_marker(prefix: Path) -> bool:
    base = prefix / BASE
    if not exists(base):
        return False
    safe_parent_chain(prefix, base)
    return _is_valid_pending_install_marker(base / PENDING_INSTALL_MARKER)


def _ensure_pending_install_marker(prefix: Path) -> None:
    base = prefix / BASE
    safe_parent_chain(prefix, base)
    if not exists(base):
        base.mkdir(parents=True, exist_ok=True)
    marker = base / PENDING_INSTALL_MARKER
    if exists(marker):
        if not _is_valid_pending_install_marker(marker):
            raise InstallError("待续安装标记无效或为符号链接，已停止：{}".format(marker))
        return
    _write_atomic_marker(marker, PENDING_INSTALL_PAYLOAD)


def _parse_committed_object(data: object) -> _CommittedAction:
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data.get("schema") != 1:
        raise InstallError("提交记录格式不受支持。")
    action = data.get("action")
    if action == "installed":
        if not ({"schema", "action"} <= set(data) <= {"schema", "action", "files"}):
            raise InstallError("提交记录格式不受支持。")
        files: Optional[dict[str, str]] = None
        if "files" in data:
            if data["files"] is None:
                raise InstallError("提交记录格式不受支持。")
            files = checked_hashes(data["files"])
        return _CommittedAction(action="installed", files=files)
    if action == "uninstalled":
        if set(data) != {"schema", "action"}:
            raise InstallError("提交记录格式不受支持。")
        return _CommittedAction(action="uninstalled")
    raise InstallError("提交记录格式不受支持。")


def _read_committed_marker(prefix: Path) -> Optional[_CommittedAction]:
    base = prefix / BASE
    if not exists(base):
        return None
    marker = base / COMMITTED_MARKER
    if not exists(marker):
        return None
    safe_parent_chain(prefix, base)
    if not regular(marker):
        raise InstallError("提交记录不是普通文件或为符号链接，已停止：{}".format(marker))
    return _parse_committed_object(read_json(marker, "提交记录"))


def _is_valid_committed_marker(path: Path) -> bool:
    try:
        if not regular(path):
            return False
        _parse_committed_object(read_json(path, "提交记录"))
    except (OSError, InstallError, UnicodeError):
        return False
    return True


def _write_committed_marker(
    prefix: Path,
    committed: _CommittedAction,
    *,
    replace_existing: bool = False,
) -> None:
    base = prefix / BASE
    safe_parent_chain(prefix, base)
    if not exists(base):
        base.mkdir(parents=True, exist_ok=True)
    marker = base / COMMITTED_MARKER
    marker_exists = exists(marker)
    if marker_exists:
        if not _is_valid_committed_marker(marker):
            raise InstallError("提交记录无效或为符号链接，已停止：{}".format(marker))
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
    _fsync_dir_required(path.parent)


def _remove_verified_json_marker(
    prefix: Path,
    filename: str,
    expected_payload: dict[str, object],
    label: str,
) -> None:
    base = prefix / BASE
    marker = base / filename
    if not exists(marker):
        return
    safe_parent_chain(prefix, base)
    if read_json(marker, label) != expected_payload:
        raise InstallError("{}校验失败或无法清理：{}".format(label, marker))
    try:
        _remove_owned_file(marker)
    except OSError as error:
        raise InstallError("{}校验失败或无法清理：{}（{}）".format(label, marker, error)) from error


def _remove_pending_install_marker(prefix: Path) -> None:
    _remove_verified_json_marker(prefix, PENDING_INSTALL_MARKER, PENDING_INSTALL_PAYLOAD, "待续安装标记")


def _remove_committed_marker(prefix: Path) -> None:
    committed = _read_committed_marker(prefix)
    if committed is None:
        return
    _remove_verified_json_marker(prefix, COMMITTED_MARKER, committed.to_dict(), "提交记录")


def _has_uncommitted_initial_install(prefix: Path) -> bool:
    base = prefix / BASE
    if not exists(base):
        return False
    safe_parent_chain(prefix, base)
    try:
        base_info = base.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(base_info.st_mode) or reparse_point(base_info):
        return False
    pending = base / TRANSACTION
    if exists(pending):
        try:
            journal = _parse_journal(pending)
            if journal.old_files is None and journal.new_files is not None:
                return True
        except (OSError, InstallError, UnicodeError):
            pass
    staging = base / STAGING
    if exists(staging):
        try:
            staging_info = staging.lstat()
            if stat.S_ISDIR(staging_info.st_mode) and not reparse_point(staging_info):
                journal = _parse_journal(staging)
                if journal.old_files is None and journal.new_files is not None:
                    return True
        except (OSError, InstallError, UnicodeError):
            pass
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not INIT_INSTALL_NAME.fullmatch(entry.name):
            continue
        try:
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode) and not reparse_point(info):
                return True
        except OSError:
            continue
    return False


def check_base(prefix, *, allow_committed: bool = False):
    base = prefix / BASE
    safe_parent_chain(prefix, base)
    if base.exists():
        allowed = (
            {"state", PRESERVED_DIR, "bin", LOCK_NAME, BACKUPS, BIN_BACKUPS_DIR, BIN_PRESERVED_DIR}
            if WINDOWS
            else {"state", PRESERVED_DIR}
        )
        if _is_valid_pending_install_marker(base / PENDING_INSTALL_MARKER):
            allowed.add(PENDING_INSTALL_MARKER)
        if allow_committed and _is_valid_committed_marker(base / COMMITTED_MARKER):
            allowed.add(COMMITTED_MARKER)
        unknown = {p.name for p in base.iterdir()} - allowed
        if unknown:
            raise InstallError("安装目录已有文件，拒绝覆盖：{}（{}）".format(base, "、".join(sorted(unknown))))
        if exists(base / PRESERVED_DIR):
            safe_parent_chain(prefix, base / PRESERVED_DIR)
    state = prefix / STATE
    safe_parent_chain(prefix, state)


def _source_payloads() -> dict[str, bytes]:
    source = Path(__file__).resolve().parents[1]
    source_files = [(source / "main.py", Path("main.py"))]
    package = source / "daily_fortune"
    safe_parent_chain(source, package)
    required = [source / "main.py", *(package / f"{name}.py" for name in REQUIRED_MODULES)]
    missing = [path.relative_to(source).as_posix() for path in required if not regular(path)]
    if missing:
        raise InstallError("源码不完整或文件不是普通文件：{}".format("、".join(missing)))
    source_files.extend((p, Path("daily_fortune") / p.name) for p in sorted(package.glob("*.py")))
    package_re = re.compile(r"daily_fortune/[A-Za-z_][A-Za-z_0-9]*\.py\Z")
    payloads: dict[str, bytes] = {}
    for original, relative in source_files:
        rel_str = relative.as_posix()
        if not regular(original) or (rel_str != "main.py" and not package_re.fullmatch(rel_str)):
            raise InstallError("源码包含不支持的文件：{}".format(original))
        payloads[rel_str] = original.read_bytes()
    return payloads


def application_payloads():
    raw = _source_payloads()
    rid = _release_id(raw)
    release_root = APP / "releases" / rid
    payloads: dict[str, bytes] = {
        (APP / "main.py").as_posix(): _trampoline_bytes(),
    }
    for relative in sorted(raw):
        if relative != "main.py":
            payloads[(release_root / relative).as_posix()] = raw[relative]
    payloads[(release_root / "main.py").as_posix()] = raw["main.py"]
    return payloads


def _receipt_schema(files: dict[str, str]) -> int:
    # A migrated installation owns both the active release and the original
    # flat modules. Never reinterpret an old, malformed mixed receipt.
    return 2 if _has_flat_package(files) and _release_id_for_files(files) else 1


def receipt_bytes(files):
    receipt = {"schema": _receipt_schema(files), "files": files}
    return (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def launcher_bytes(prefix):
    if WINDOWS:
        python = _launcher_python()
        batch_python = python.replace("%", "%%")
        launcher = (
            '@echo off\r\n'
            'setlocal DisableDelayedExpansion\r\n'
            'set "DAILY_FORTUNE_CODEPAGE="\r\n'
            'for /f "tokens=2 delims=:" %%A in (\'chcp 2^>nul\') do set "DAILY_FORTUNE_CODEPAGE=%%A"\r\n'
            'if defined DAILY_FORTUNE_CODEPAGE set "DAILY_FORTUNE_CODEPAGE=%DAILY_FORTUNE_CODEPAGE: =%"\r\n'
            'chcp 65001 >nul 2>&1\r\n'
            'set NoDefaultCurrentDirectoryInExePath=1\r\n'
            'set "DAILY_FORTUNE_HOME=%~dp0..\\state"\r\n'
            f'if exist "{batch_python}" goto run-python\r\n'
            'echo Daily Fortune: the installed Python is unavailable. Run update.ps1. 1>&2\r\n'
            'set "DAILY_FORTUNE_EXIT=1"\r\n'
            'goto restore-codepage\r\n'
            ':run-python\r\n'
            f'"{batch_python}" -I -B "%~dp0..\\app\\main.py" %*\r\n'
            'set "DAILY_FORTUNE_EXIT=%errorlevel%"\r\n'
            ':restore-codepage\r\n'
            'if defined DAILY_FORTUNE_CODEPAGE chcp %DAILY_FORTUNE_CODEPAGE% >nul 2>&1\r\n'
            'endlocal & exit /b %DAILY_FORTUNE_EXIT%\r\n'
        )
        return launcher.encode("utf-8")
    python = _launcher_python()
    quoted_python = shlex.quote(python)
    app_main = shlex.quote(str(prefix / APP / "main.py"))
    launcher = (
        "#!/bin/sh\n"
        "# Installed by Daily Fortune; user data is kept on uninstall.\n"
        "export DAILY_FORTUNE_HOME={}\n"
        "if [ ! -x {} ]; then\n"
        "  printf '%s\\n' '今日运势：原 Python 解释器已不可用；请运行 PYTHON=/新路径/python3 ./update.sh 修复。' >&2\n"
        "  exit 1\n"
        "fi\n"
        "exec {} -I -B {} \"$@\"\n"
    ).format(
        shlex.quote(str(prefix / STATE)),
        quoted_python,
        quoted_python,
        app_main,
    )
    return launcher.encode("utf-8")


def _base_interpreter(python: str) -> str:
    """Resolve a virtual environment's Python to the one it was created from.

    The command only needs the standard library, and a launcher bound to an
    environment would stop working as soon as that environment is deleted.
    """
    path = Path(python)
    config = next((c for c in (path.parent / "pyvenv.cfg", path.parent.parent / "pyvenv.cfg") if regular(c)), None)
    if config is None:
        return python
    lines = config.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    settings = {key.strip().lower(): value.strip() for key, _, value in (line.partition("=") for line in lines)}
    # "home" keeps the entry the environment was created from, such as Homebrew's
    # versionless directory. "executable" can name a patch release removed later.
    for name in (path.name, path.resolve().name, "python3"):
        base = Path(settings.get("home", "")) / name
        with suppress(OSError):
            if base.is_absolute() and os.access(base, os.X_OK) and os.path.samefile(base, path):
                return str(base)
    for key in ("executable", "base-executable"):
        recorded = settings.get(key, "")
        if os.path.isabs(recorded) and os.access(recorded, os.X_OK):
            return recorded
    return python


def _launcher_python():
    # The Windows scripts have already checked the interpreter running this file;
    # an unrelated PYTHON variable must not replace it.
    candidate = sys.executable if WINDOWS else os.environ.get("PYTHON") or sys.executable
    if not os.path.isabs(candidate):
        resolved = shutil.which(candidate)
        if not resolved:
            raise InstallError("无法确定 Python 解释器绝对路径：{}".format(candidate))
        candidate = resolved
    return _base_interpreter(os.path.abspath(candidate))


def check_install_target(prefix):
    conflict = shutil.which(COMMAND)
    if conflict:
        raise InstallError("PATH 已有同名命令，拒绝覆盖或遮蔽：{}".format(conflict))
    check_base(prefix)
    safe_parent_chain(prefix, prefix / "bin")
    if exists(prefix / LAUNCHER):
        raise InstallError("命令文件已存在，拒绝覆盖：{}".format(prefix / LAUNCHER))


def _print_install_complete(prefix: Path) -> None:
    print("安装完成：{}".format(prefix / LAUNCHER))
    if WINDOWS:
        print("运行：& {}".format(powershell_quote(prefix / LAUNCHER)))
        print("要在当前 PowerShell 中使用 daily-fortune 命令，执行：")
        print("  $env:Path = {} + ';' + $env:Path".format(powershell_quote(prefix / "bin")))
        print("卸载：在源码目录执行 .\\uninstall.ps1 -Prefix {}（保留用户标识）。".format(powershell_quote(prefix)))
        return
    path_entries = []
    for item in os.environ.get("PATH", "").split(os.pathsep):
        if not item:
            continue
        try:
            path_entries.append(str(Path(item).expanduser().resolve()))
        except (OSError, RuntimeError):
            continue
    if str(prefix / "bin") not in path_entries:
        print("该目录尚未加入 PATH。当前终端执行：")
        print("  export PATH={}:\"$PATH\"".format(shlex.quote(str(prefix / "bin"))))
        print("若希望新终端生效，请自行将上一行加入 ~/.zshrc（安装器不会修改 shell 配置）。")
    print("运行：{}".format(COMMAND))
    print("卸载：在源码目录执行 sh uninstall.sh --prefix {}（保留用户标识）。".format(shlex.quote(str(prefix))))


def _remaining_archives(prefix: Path) -> list[Path]:
    """List backups and archives that uninstalling leaves in place."""
    bin_dir = prefix / LAUNCHER.parent
    found = [
        directory
        for directory in (
            prefix / BASE / PRESERVED_DIR,
            *(parent / name for parent in (prefix, bin_dir) for name in (BIN_BACKUPS_DIR, BIN_PRESERVED_DIR)),
        )
        if exists(directory) and any(directory.iterdir())
    ]
    parent = prefix / BACKUPS if WINDOWS else (prefix / BASE).parent
    if exists(parent):
        found.extend(
            entry for entry in sorted(parent.iterdir()) if entry.name.startswith((BACKUP_PREFIX, PRESERVED_PREFIX))
        )
    return found


def _print_uninstall_complete(prefix: Path) -> None:
    print("卸载完成。已保留用户数据：{}".format(prefix / STATE))
    print("保留该目录可在重新安装后延续同一用户的每日结果；本工具不会自动删除它。")
    with suppress(OSError):
        remaining = _remaining_archives(prefix)
        if remaining:
            print("以下旧版备份和归档也未删除，确认不再需要后可手动删除：")
            for path in remaining:
                print("  {}".format(path))


def _expected_install_files(prefix: Path) -> dict[str, str]:
    payloads = application_payloads()
    expected = {relative: digest(content) for relative, content in payloads.items()}
    expected[LAUNCHER.as_posix()] = digest(launcher_bytes(prefix))
    return expected


def install(prefix):
    check_install_target(prefix)
    payloads = application_payloads()
    launcher_content = launcher_bytes(prefix)
    new_files = {relative: digest(content) for relative, content in payloads.items()}
    new_files[LAUNCHER.as_posix()] = digest(launcher_content)
    staged_launcher_rel = (LAUNCHER.parent / (STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
    made_dirs: list[Path] = []
    try:
        make_dir(prefix, prefix / "bin", made_dirs)
        make_dir(prefix, prefix / BASE, made_dirs)
        make_dir(prefix, prefix / STATE, made_dirs, mode=0o700)
        with prepare_change(
            prefix,
            old_files=None,
            new_files=new_files,
            staged_launcher=staged_launcher_rel,
        ) as draft:
            stage = draft / "new"
            for relative, content in payloads.items():
                target = stage / Path(relative).relative_to(BASE)
                target.parent.mkdir(parents=True, exist_ok=True)
                write_new(target, content, 0o644)
            write_new(stage / RECEIPT.name, receipt_bytes(new_files), 0o600)
            # Keep the initial launcher on bin/'s own filesystem so publishing it never hits EXDEV.
            write_new(prefix / staged_launcher_rel, launcher_content, 0o755)
            version = verify_application(stage / "app")
            apply_change(
                prefix,
                draft,
                old_files=None,
                new_files=new_files,
                version=version,
                staged_launcher=staged_launcher_rel,
            )
    except (OSError, InstallError, KeyboardInterrupt):
        for path in reversed(made_dirs):
            with suppress(OSError):
                path.rmdir()
        raise
    _print_install_complete(prefix)
    _remove_committed_marker(prefix)


def powershell_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InstallError("安装清单存在重复字段。")
        result[key] = value
    return result


def _load_json_bytes(raw: bytes, description: str):
    if len(raw) > 1024 * 1024:
        raise InstallError("{}异常大。".format(description))
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (ValueError, RecursionError, UnicodeError) as error:
        raise InstallError("{}损坏：{}".format(description, error)) from error


def read_json(path, description):
    if not regular(path):
        raise InstallError("未找到普通{}：{}".format(description, path))
    if path.stat().st_size > 1024 * 1024:
        raise InstallError("{}异常大。".format(description))
    return _load_json_bytes(path.read_bytes(), description)


def _checked_receipt_object(receipt) -> dict[str, str]:
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"schema", "files"}
        or type(receipt["schema"]) is not int
    ):
        raise InstallError("安装清单格式不受支持。")
    files = checked_hashes(receipt["files"])
    if receipt["schema"] != _receipt_schema(files):
        raise InstallError("安装清单格式不受支持。")
    return files


def read_receipt(path):
    return _checked_receipt_object(read_json(path, "安装清单"))


def checked_hashes(files) -> dict[str, str]:
    if not isinstance(files, dict):
        raise InstallError("安装清单格式不受支持。")
    launcher_key = LAUNCHER.as_posix()
    main_key = (APP / "main.py").as_posix()
    if launcher_key not in files or main_key not in files:
        raise InstallError("安装清单缺少必要文件。")
    legacy_pkg_re = _legacy_package_re()
    release_main_re = _release_main_re()
    release_pkg_re = _release_package_re()
    saw_legacy = False
    release_ids: set[str] = set()
    for relative, expected in files.items():
        if not isinstance(relative, str):
            raise InstallError("安装清单路径越界或不受支持：{}".format(relative))
        if relative not in {launcher_key, main_key}:
            release_match = release_main_re.fullmatch(relative) or release_pkg_re.fullmatch(relative)
            if release_match is not None:
                release_ids.add(release_match.group("rid"))
            elif legacy_pkg_re.fullmatch(relative):
                saw_legacy = True
            else:
                raise InstallError("安装清单路径越界或不受支持：{}".format(relative))
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise InstallError("安装清单校验值损坏。")
    if saw_legacy and not _has_flat_package(files):
        raise InstallError("安装清单缺少必要文件。")
    if len(release_ids) > 1:
        raise InstallError("安装清单格式不受支持。")
    if release_ids:
        rid = next(iter(release_ids))
        versioned_required = {
            (APP / "releases" / rid / "main.py").as_posix(),
            (APP / "releases" / rid / "daily_fortune/__init__.py").as_posix(),
        }
        if not versioned_required.issubset(files):
            raise InstallError("安装清单缺少必要文件。")
    elif (APP / "daily_fortune/__init__.py").as_posix() not in files:
        raise InstallError("安装清单缺少必要文件。")
    return files


def _wait_for_lock(try_lock: Callable[[], object]) -> None:
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    announced = False
    while True:
        try:
            try_lock()
            return
        except OSError as error:
            # A lock held elsewhere is EAGAIN on POSIX and EACCES on Windows.
            if error.errno not in {errno.EAGAIN, errno.EACCES}:
                raise
        if time.monotonic() >= deadline:
            raise InstallError(
                "等待其他安装、更新或卸载任务超过 {} 秒，已停止。请确认它们已结束后重试。".format(LOCK_WAIT_SECONDS)
            )
        if not announced:
            print("正在等待其他安装、更新或卸载任务结束……", file=sys.stderr, flush=True)
            announced = True
        time.sleep(0.2)


@contextmanager
def installation_lock(prefix):
    base = prefix / BASE
    if WINDOWS:
        safe_parent_chain(prefix, base)
        if not base.is_dir():
            raise InstallError("没有找到安装目录，请先执行 {}：{}".format(INSTALL_SCRIPT, base))
        lock = base / LOCK_NAME
        fd = _open_windows_install_lock(lock)
        with os.fdopen(fd, "a+b") as stream:
            stream.seek(0)
            # Windows accepts locking a byte beyond EOF. Closing the handle
            # releases the lock and leaves the inode for the next process.
            _wait_for_lock(
                lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[name-defined]
            )
            yield
        return
    # Lock one stable directory for all operations. Using prefix would allow a
    # first installer to change the lock inode while a waiter is queued.
    lock_directory = Path(prefix.anchor)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_directory, flags)
    try:
        _wait_for_lock(lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB))  # type: ignore[name-defined]
        yield
    finally:
        os.close(fd)


def _open_windows_install_lock(path):
    if not WINDOWS:
        raise InstallError("Windows 安装锁只能在 Windows 上打开。")
    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    invalid = wintypes.HANDLE(-1).value
    access = 0x80000000 | 0x40000000
    share = 0x1 | 0x2
    flags = 0x00200000
    handle = create_file(str(path), access, share, None, 4, flags, None)
    if handle == invalid:
        raise getattr(ctypes, "WinError")(getattr(ctypes, "get_last_error")())
    try:
        fd = getattr(msvcrt, "open_osfhandle")(  # type: ignore[name-defined]
            handle,
            getattr(os, "O_BINARY") | getattr(os, "O_NOINHERIT") | os.O_RDWR,
        )
    except BaseException:
        close_handle(handle)
        raise
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        ):
            raise InstallError("安装锁必须是普通文件，且不能是重解析点：{}".format(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def check_removable(path):
    info = path.lstat()
    if sys.platform == "win32":
        blocked = (
            stat.S_ISREG(info.st_mode)
            and getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_READONLY", 0x1)
        )
    else:
        flags = stat.UF_IMMUTABLE | stat.SF_IMMUTABLE | stat.UF_APPEND | stat.SF_APPEND
        blocked = getattr(info, "st_flags", 0) & flags
    if blocked:
        raise InstallError("文件或目录具有只读或不可变标志，尚未卸载：{}".format(path))


def check_file(path, expected):
    if not regular(path) or digest(path.read_bytes()) != expected:
        raise _DamagedInstallation("文件已改动、缺失或为符号链接：{}".format(path))


def _name_list(names) -> str:
    listed = sorted(names)
    return "、".join(listed[:5]) + (" 等 {} 个".format(len(listed)) if len(listed) > 5 else "")


def check_application(app, files):
    rid = _release_id_for_files(files)
    allowed_dirs: set[Path] = set()
    if _has_flat_package(files):
        safe_parent_chain(app.parent, app / "daily_fortune")
        allowed_dirs.add(app / "daily_fortune")
    if rid is not None:
        package = app / "releases" / rid / "daily_fortune"
        safe_parent_chain(app.parent, package)
        allowed_dirs.update({app / "releases", app / "releases" / rid, package})
    actual: set[str] = set()
    for current, directories, names in os.walk(app, followlinks=False):
        for name in directories:
            path = Path(current) / name
            if path not in allowed_dirs:
                raise _DamagedInstallation("程序目录含未知目录或符号链接：{}".format(path))
        actual.update((Path(current) / name).relative_to(app).as_posix() for name in names)
    expected = {Path(relative).relative_to(APP).as_posix(): value
                for relative, value in files.items() if relative != LAUNCHER.as_posix()}
    if actual != expected.keys():
        problems = "；".join(
            "{}：{}".format(title, _name_list(names))
            for title, names in (("缺失", expected.keys() - actual), ("未知", actual - expected.keys()))
            if names
        )
        raise _DamagedInstallation("程序文件缺失或含未知文件（{}），请检查 {}。".format(problems, app))
    for relative, value in expected.items():
        check_file(app / relative, value)


def check_installation(
    prefix,
    *,
    removing=False,
    allow_pending=False,
    allow_markers=False,
    allow_staging=False,
):
    base = prefix / BASE
    safe_parent_chain(prefix, base)
    if exists(base / PRESERVED_DIR):
        safe_parent_chain(prefix, base / PRESERVED_DIR)
    try:
        files = read_receipt(prefix / RECEIPT)
    except InstallError as error:
        if exists(prefix / APP):
            raise _DamagedInstallation(str(error)) from error
        raise
    allowed = {"app", "state", PRESERVED_DIR, "receipt.json"}
    if WINDOWS:
        allowed.update({"bin", LOCK_NAME, BACKUPS, BIN_BACKUPS_DIR, BIN_PRESERVED_DIR})
    if allow_pending:
        allowed.add(TRANSACTION)
    if allow_pending or allow_markers:
        if _is_valid_pending_install_marker(base / PENDING_INSTALL_MARKER):
            allowed.add(PENDING_INSTALL_MARKER)
        if _is_valid_committed_marker(base / COMMITTED_MARKER):
            allowed.add(COMMITTED_MARKER)
    if allow_staging:
        allowed.add(STAGING)
    if not removing:
        for entry in base.iterdir():
            if entry.name.startswith(BIN_CLEANUP_PREFIX) and _parse_bin_cleanup_record(entry) is not None:
                allowed.add(entry.name)
    unknown = set(p.name for p in base.iterdir()) - allowed
    if unknown:
        raise _DamagedInstallation("安装目录含未知文件：{}".format("、".join(sorted(unknown))))
    safe_parent_chain(prefix, prefix / STATE)
    launcher = prefix / LAUNCHER
    safe_parent_chain(prefix, launcher.parent)
    if removing:
        # Verify write and search permission for every unlink/rmdir parent
        # before removing the first file.
        removal_parents = {prefix / Path(relative).parent for relative in files}
        removal_parents.update({base, prefix / APP})
        if _release_id_for_files(files) is not None:
            removal_parents.add(prefix / APP / "releases")
        for parent in sorted(removal_parents):
            safe_parent_chain(prefix, parent)
            if not os.access(parent, os.W_OK | os.X_OK):
                raise InstallError("卸载所需目录不存在或缺少写入、执行权限，尚未删除文件：{}".format(parent))
    check_application(prefix / APP, files)
    check_file(launcher, files[LAUNCHER.as_posix()])
    if removing:
        for path in removal_parents | {prefix / RECEIPT, *(prefix / relative for relative in files)}:
            check_removable(path)
    return files


def uninstall(prefix):
    files = check_installation(prefix, removing=True)
    staged_launcher_rel = (LAUNCHER.parent / (STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
    with prepare_change(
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
    _print_uninstall_complete(prefix)
    _remove_committed_marker(prefix)


RENAME_SWAP = 0x00000002
RENAME_EXCL = 0x00000004
_RENAME_SWAP_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("ENOTSUP", "EOPNOTSUPP", "EINVAL", "ENOSYS")
    if isinstance((code := getattr(errno, name, None)), int)
)


def _supports_rename_swap() -> bool:
    return sys.platform == "darwin"


def _darwin_renamex_np(source, target, flags: int) -> None:
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(os.fsencode(source), os.fsencode(target), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(source), None, str(target))


def _rename_no_replace(source, target):
    if sys.platform == "win32":
        # Windows rename is exclusive when the destination already exists.
        if exists(target):
            raise FileExistsError(str(target))
        os.rename(source, target)
        return
    if sys.platform == "darwin":
        # Darwin's renamex_np with RENAME_EXCL refuses to replace an existing
        # destination even if it appeared after our checks. See sys/stdio.h.
        _darwin_renamex_np(source, target, RENAME_EXCL)
        return
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        try:
            renameat2 = libc.renameat2
        except AttributeError as error:
            raise OSError(errno.ENOSYS, "renameat2 is unavailable", str(source)) from error
        renameat2.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        renameat2.restype = ctypes.c_int
        if renameat2(
            -100,
            os.fsencode(source),
            -100,
            os.fsencode(target),
            1,
        ) == 0:
            return
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise FileExistsError(error, os.strerror(error), str(target))
        raise OSError(error, os.strerror(error), str(source), None, str(target))
    raise OSError(
        errno.ENOSYS,
        "this POSIX platform lacks an atomic no-replace rename",
        str(source),
        None,
        str(target),
    )


def rename_exclusive(source, target):
    _rename_no_replace(source, target)


def replace_file_with_backup(source, target, backup):
    if sys.platform != "win32":
        raise OSError(errno.ENOSYS, "atomic replace with backup requires Windows")
    src_path = Path(source)
    dst_path = Path(target)
    backup_path = Path(backup)
    src_info = src_path.lstat()
    if not stat.S_ISREG(src_info.st_mode) or stat.S_ISLNK(src_info.st_mode) or reparse_point(src_info):
        raise InstallError("替换源文件不是普通文件或为符号链接，已停止：{}".format(src_path))
    dst_info = dst_path.lstat()
    if not stat.S_ISREG(dst_info.st_mode) or stat.S_ISLNK(dst_info.st_mode) or reparse_point(dst_info):
        raise InstallError("替换目标不是普通文件或为符号链接，已停止：{}".format(dst_path))
    if exists(backup_path):
        raise FileExistsError(str(backup_path))
    kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    replace = kernel32.ReplaceFileW
    replace.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
    )
    replace.restype = wintypes.BOOL
    if not replace(
        str(dst_path),
        str(src_path),
        str(backup_path),
        0,
        None,
        None,
    ):
        code = getattr(ctypes, "get_last_error")()
        error = getattr(ctypes, "WinError")(code)
        # ERROR_UNABLE_TO_MOVE_REPLACEMENT_2 leaves the original under
        # the backup name. Restore it even when this call is itself a rollback.
        if code == 1177 and not exists(dst_path) and regular(backup_path):
            if os.path.samestat(dst_info, backup_path.lstat()):
                with suppress(FileExistsError):
                    rename_exclusive(backup_path, dst_path)
        raise error


def rename_swap(source, target):
    if not _supports_rename_swap():
        code: int = getattr(errno, "ENOTSUP", errno.EINVAL)
        raise OSError(code, os.strerror(code), str(source), None, str(target))
    src_path = Path(source)
    dst_path = Path(target)
    for path in (src_path, dst_path):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or reparse_point(info):
            raise InstallError("交换路径为符号链接或重解析点，已停止：{}".format(path))
    _darwin_renamex_np(src_path, dst_path, RENAME_SWAP)


def _exchange_data(source: Path, target: Path) -> None:
    """HFS+ supports exchanging file contents, but not RENAME_SWAP."""
    try:
        exchange = ctypes.CDLL(None, use_errno=True).exchangedata
    except AttributeError as error:
        raise OSError(errno.ENOTSUP, "exchangedata unavailable") from error
    exchange.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    exchange.restype = ctypes.c_int
    fsopt_nofollow = 0x00000001
    if exchange(os.fsencode(source), os.fsencode(target), fsopt_nofollow) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(target))


def _exchange_slot(source: Path, target: Path, kind: str, *, publishing: bool = False) -> None:
    try:
        rename_swap(source, target)
        return
    except OSError as error:
        if sys.platform != "darwin" or kind == "receipt" or error.errno not in _RENAME_SWAP_UNSUPPORTED_ERRNOS:
            raise
    # Never remove an entry point to make room for its replacement. Exchange
    # both data forks on HFS+, or stop with the current command still present.
    for path in (source, target):
        if not regular(path) or path.lstat().st_nlink != 1:
            raise InstallError("入口不是独立普通文件，已停止原子切换：{}".format(path))
    if source.stat().st_dev != target.stat().st_dev:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), str(source), None, str(target))
    if publishing:
        # HFS+ retains the mode and ACL at each name. Preserve these in the
        # staged file too, so the captured backup retains the old metadata.
        _copy_file_metadata(target, source)
    try:
        _exchange_data(source, target)
    except OSError as error:
        if error.errno in _RENAME_SWAP_UNSUPPORTED_ERRNOS:
            raise InstallError("文件系统不支持原子切换入口，已保留原文件：{}".format(target)) from error
        raise


class _ConcurrentModificationError(InstallError):
    pass


_XATTR_NOFOLLOW = 0x0001
_XATTR_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("ENOTSUP", "EOPNOTSUPP", "ENOSYS")
    if isinstance((code := getattr(errno, name, None)), int)
)
# macOS stamps this attribute with the app that wrote the file. setxattr reports
# success but the kernel keeps its own value, so it can never be carried over.
_SYSTEM_MANAGED_XATTRS = frozenset({b"com.apple.provenance"})
_ACL_TYPE_EXTENDED = 0x00000100
_COPYFILE_ACL = 1 << 0


def _copy_darwin_xattrs(
    list_fn,
    get_fn,
    set_fn,
    src_arg,
    dst_arg,
    src_label: Path,
    dst_label: Path,
    options: int,
) -> None:
    def read_names() -> list[bytes]:
        for _ in range(4):
            ctypes.set_errno(0)
            size = list_fn(src_arg, None, 0, options)
            if size == 0:
                return []
            if size < 0:
                err = ctypes.get_errno() or errno.EIO
                if err in _XATTR_UNSUPPORTED_ERRNOS:
                    return []
                raise InstallError(
                    "无法读取源文件扩展属性列表（{}）：{}".format(os.strerror(err), src_label)
                )
            buf = ctypes.create_string_buffer(size)
            ctypes.set_errno(0)
            got = list_fn(src_arg, buf, size, options)
            if got == 0:
                return []
            if got < 0:
                err = ctypes.get_errno() or errno.EIO
                if err == errno.ERANGE:
                    continue
                if err in _XATTR_UNSUPPORTED_ERRNOS:
                    return []
                raise InstallError(
                    "无法读取源文件扩展属性列表（{}）：{}".format(os.strerror(err), src_label)
                )
            return [name for name in buf.raw[:got].split(b"\0") if name]
        raise InstallError("读取源文件扩展属性列表时属性长度持续变化：{}".format(src_label))

    def read_value(
        arg,
        path_obj: Path,
        attr_name: bytes,
    ) -> bytes:
        attr_label = attr_name.decode("utf-8", errors="replace")
        for _ in range(4):
            ctypes.set_errno(0)
            vsize = get_fn(arg, attr_name, None, 0, 0, options)
            if vsize < 0:
                err = ctypes.get_errno() or errno.EIO
                raise InstallError(
                    "无法读取扩展属性 {}（{}）：{}".format(attr_label, os.strerror(err), path_obj)
                )
            if vsize == 0:
                return b""
            vbuf = ctypes.create_string_buffer(vsize)
            ctypes.set_errno(0)
            vgot = get_fn(arg, attr_name, vbuf, vsize, 0, options)
            if vgot < 0:
                err = ctypes.get_errno() or errno.EIO
                if err == errno.ERANGE:
                    continue
                raise InstallError(
                    "无法读取扩展属性 {}（{}）：{}".format(attr_label, os.strerror(err), path_obj)
                )
            return vbuf.raw[:vgot]
        raise InstallError("读取扩展属性 {} 时属性值长度持续变化：{}".format(attr_label, path_obj))

    for name in read_names():
        if name in _SYSTEM_MANAGED_XATTRS:
            continue
        attr_label = name.decode("utf-8", errors="replace")
        value = read_value(src_arg, src_label, name)
        vbuf = ctypes.create_string_buffer(value, len(value)) if value else ctypes.create_string_buffer(1)
        ctypes.set_errno(0)
        rc = set_fn(dst_arg, name, vbuf, len(value), 0, options)
        if rc != 0:
            err = ctypes.get_errno() or errno.EIO
            if err in _XATTR_UNSUPPORTED_ERRNOS:
                raise InstallError(
                    "目标卷不支持扩展属性，无法保留属性 {}：{}".format(attr_label, dst_label)
                )
            raise InstallError(
                "无法写入扩展属性 {}（{}）：{}".format(attr_label, os.strerror(err), dst_label)
            )
        readback = read_value(dst_arg, dst_label, name)
        if readback != value:
            raise InstallError(
                "扩展属性 {} 写入后读回校验不一致：{}".format(attr_label, dst_label)
            )


def _copy_os_xattrs(src_ref, dst_ref, src_label: Path, dst_label: Path, *, use_nofollow: bool) -> None:
    os_listxattr = getattr(os, "listxattr", None)
    os_getxattr = getattr(os, "getxattr", None)
    os_setxattr = getattr(os, "setxattr", None)
    if os_listxattr is None or os_getxattr is None or os_setxattr is None:
        return
    try:
        attrs = os_listxattr(src_ref, follow_symlinks=False) if use_nofollow else os_listxattr(src_ref)
    except OSError as error:
        if error.errno in _XATTR_UNSUPPORTED_ERRNOS:
            return
        detail = error.strerror or os.strerror(error.errno or errno.EIO)
        raise InstallError("无法读取源文件扩展属性列表（{}）：{}".format(detail, src_label)) from error
    for attr in attrs:
        attr_label = attr.decode("utf-8", errors="replace") if isinstance(attr, bytes) else str(attr)
        try:
            value = os_getxattr(src_ref, attr, follow_symlinks=False) if use_nofollow else os_getxattr(src_ref, attr)
        except OSError as error:
            detail = error.strerror or os.strerror(error.errno or errno.EIO)
            raise InstallError("无法读取扩展属性 {}（{}）：{}".format(attr_label, detail, src_label)) from error
        try:
            if use_nofollow:
                os_setxattr(dst_ref, attr, value, follow_symlinks=False)
            else:
                os_setxattr(dst_ref, attr, value)
        except OSError as error:
            if error.errno in _XATTR_UNSUPPORTED_ERRNOS:
                raise InstallError(
                    "目标卷不支持扩展属性，无法保留属性 {}：{}".format(attr_label, dst_label)
                ) from error
            detail = error.strerror or os.strerror(error.errno or errno.EIO)
            raise InstallError("无法写入扩展属性 {}（{}）：{}".format(attr_label, detail, dst_label)) from error
        try:
            readback = os_getxattr(dst_ref, attr, follow_symlinks=False) if use_nofollow else os_getxattr(dst_ref, attr)
        except OSError as error:
            detail = error.strerror or os.strerror(error.errno or errno.EIO)
            raise InstallError("无法读回扩展属性 {}（{}）：{}".format(attr_label, detail, dst_label)) from error
        if readback != value:
            raise InstallError("扩展属性 {} 写入后读回校验不一致：{}".format(attr_label, dst_label))


def _copy_posix_xattrs(source: Path, target: Path) -> None:
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        listxattr = libc.listxattr
        listxattr.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int)
        listxattr.restype = ctypes.c_ssize_t
        getxattr = libc.getxattr
        getxattr.argtypes = (
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        )
        getxattr.restype = ctypes.c_ssize_t
        setxattr = libc.setxattr
        setxattr.argtypes = (
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        )
        setxattr.restype = ctypes.c_int
        _copy_darwin_xattrs(
            listxattr,
            getxattr,
            setxattr,
            os.fsencode(source),
            os.fsencode(target),
            source,
            target,
            _XATTR_NOFOLLOW,
        )
        return
    _copy_os_xattrs(source, target, source, target, use_nofollow=True)


def _copy_fd_posix_xattrs(src_fd: int, dst_fd: int, src_label: Path, dst_label: Path) -> None:
    if sys.platform == "win32":
        return
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        flistxattr = libc.flistxattr
        flistxattr.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int)
        flistxattr.restype = ctypes.c_ssize_t
        fgetxattr = libc.fgetxattr
        fgetxattr.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        )
        fgetxattr.restype = ctypes.c_ssize_t
        fsetxattr = libc.fsetxattr
        fsetxattr.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_uint32,
            ctypes.c_int,
        )
        fsetxattr.restype = ctypes.c_int
        # Darwin f*xattr functions reject XATTR_NOFOLLOW with EINVAL; pass options=0 on open fds.
        _copy_darwin_xattrs(
            flistxattr,
            fgetxattr,
            fsetxattr,
            src_fd,
            dst_fd,
            src_label,
            dst_label,
            0,
        )
        return
    _copy_os_xattrs(src_fd, dst_fd, src_label, dst_label, use_nofollow=False)


def _darwin_acl_bytes_fd(fd: int, label: Path) -> bytes:
    if sys.platform != "darwin":
        return b""
    libc = ctypes.CDLL(None, use_errno=True)
    acl_get_fd_np = libc.acl_get_fd_np
    acl_get_fd_np.argtypes = (ctypes.c_int, ctypes.c_int)
    acl_get_fd_np.restype = ctypes.c_void_p
    acl_to_text = libc.acl_to_text
    acl_to_text.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ssize_t))
    acl_to_text.restype = ctypes.c_void_p
    acl_free = libc.acl_free
    acl_free.argtypes = (ctypes.c_void_p,)
    acl_free.restype = ctypes.c_int

    ctypes.set_errno(0)
    acl = acl_get_fd_np(fd, _ACL_TYPE_EXTENDED)
    if not acl:
        error = ctypes.get_errno()
        if error in {errno.ENOENT, errno.EINVAL}.union(_XATTR_UNSUPPORTED_ERRNOS):
            return b""
        raise InstallError(
            "无法读取文件访问控制列表（{}）：{}".format(os.strerror(error or errno.EIO), label)
        )
    try:
        length = ctypes.c_ssize_t()
        ctypes.set_errno(0)
        text = acl_to_text(acl, ctypes.byref(length))
        if not text or length.value < 0:
            error = ctypes.get_errno() or errno.EIO
            raise InstallError(
                "无法序列化文件访问控制列表（{}）：{}".format(os.strerror(error), label)
            )
        try:
            return ctypes.string_at(text, length.value)
        finally:
            acl_free(text)
    finally:
        acl_free(acl)


def _copy_fd_darwin_acl(
    src_fd: int,
    dst_fd: int,
    src_label: Path,
    dst_label: Path,
) -> None:
    if sys.platform != "darwin":
        return
    libc = ctypes.CDLL(None, use_errno=True)
    fcopyfile = libc.fcopyfile
    fcopyfile.argtypes = (
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    fcopyfile.restype = ctypes.c_int
    ctypes.set_errno(0)
    if fcopyfile(src_fd, dst_fd, None, _COPYFILE_ACL) != 0:
        error = ctypes.get_errno() or errno.EIO
        raise InstallError(
            "无法复制文件访问控制列表（{} -> {}）：{}".format(
                src_label,
                dst_label,
                os.strerror(error),
            )
        )
    if _darwin_acl_bytes_fd(src_fd, src_label) != _darwin_acl_bytes_fd(dst_fd, dst_label):
        raise InstallError("文件访问控制列表写入后读回校验不一致：{}".format(dst_label))


def _copy_file_metadata(source: Path, target: Path) -> None:
    if sys.platform == "win32":
        return
    mode = stat.S_IMODE(source.lstat().st_mode)
    _copy_posix_xattrs(source, target)
    if sys.platform == "darwin":
        with source.open("rb") as src_stream, target.open("r+b") as dst_stream:
            _copy_fd_darwin_acl(src_stream.fileno(), dst_stream.fileno(), source, target)
    os.chmod(target, mode)
    if stat.S_IMODE(target.lstat().st_mode) != mode:
        raise InstallError("无法恢复目标文件权限：{}".format(target))


def _write_copy_with_metadata(source: Path, target: Path, raw: bytes) -> None:
    src_mode = stat.S_IMODE(source.lstat().st_mode) if sys.platform != "win32" else 0o600
    initial_mode = (src_mode | 0o600) if sys.platform != "win32" else 0o600
    write_new(target, raw, initial_mode, sync=True)
    try:
        _copy_posix_xattrs(source, target)
        if sys.platform != "win32":
            if sys.platform == "darwin":
                with source.open("rb") as src_stream, target.open("r+b") as dst_stream:
                    _copy_fd_darwin_acl(src_stream.fileno(), dst_stream.fileno(), source, target)
            fd = os.open(str(target), os.O_RDWR)
            try:
                os.fchmod(fd, src_mode)
                if stat.S_IMODE(os.fstat(fd).st_mode) != src_mode:
                    raise InstallError("无法恢复目标文件权限：{}".format(target))
                os.fsync(fd)
            finally:
                os.close(fd)
    except BaseException:
        with suppress(OSError):
            target.unlink()
        raise


def _fsync_dir_required(directory: Path) -> None:
    if sys.platform == "win32":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError as error:
        raise InstallError("无法打开目录以同步持久化（{}）：{}".format(directory, error)) from error
    try:
        os.fsync(fd)
    except OSError as error:
        raise InstallError("无法同步目录持久化（{}）：{}".format(directory, error)) from error
    finally:
        os.close(fd)


def _fsync_archive_move(
    target_parent: Path,
    archive_root: Path,
    source_parent: Path,
) -> None:
    if not target_parent.is_relative_to(archive_root):
        raise InstallError("归档目标不在预期目录内：{}".format(target_parent))
    current = target_parent
    while True:
        _fsync_dir_required(current)
        if current == archive_root:
            break
        current = current.parent
    _fsync_dir_required(archive_root.parent)
    _fsync_dir_required(source_parent)


def verify_command(command, env=None):
    try:
        result = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", timeout=15)
    except (subprocess.TimeoutExpired, UnicodeError, OSError) as error:
        raise InstallError("程序验证失败：{}".format(error)) from error
    if result.returncode or not result.stdout.strip():
        detail = result.stderr.strip() or "程序没有返回有效输出"
        raise InstallError("程序验证失败：{}".format(detail))
    return result.stdout


def verify_application(app):
    command = [sys.executable, "-I", "-B", str(app / "main.py")]
    with tempfile.TemporaryDirectory(prefix="daily-fortune-verify-") as directory:
        env = dict(os.environ, DAILY_FORTUNE_HOME=directory, COLUMNS="76")
        version = verify_command([*command, "--version"], env)
        preview = verify_command([*command, "--date", "2026-11-08", "--plain"], env)
        if "符卡：" not in preview:
            raise InstallError("程序验证失败：未生成预览短签。")
    return version


def backup_directory(prefix):
    base = prefix / BASE
    if WINDOWS:
        directory = base / BACKUPS
        safe_parent_chain(prefix, directory)
        directory.mkdir(exist_ok=True)
        return directory
    return base.parent


def _fallback_preserved_directory(prefix: Path) -> Path:
    fallback = prefix / BASE / PRESERVED_DIR
    safe_parent_chain(prefix, fallback)
    if exists(fallback):
        info = fallback.lstat()
        if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
            raise InstallError("保留目录不是普通目录或为符号链接，已停止：{}".format(fallback))
        return fallback
    fallback.mkdir(mode=0o700, exist_ok=True)
    return fallback


def preserved_directory(prefix: Path, *, source: Optional[Path] = None) -> Path:
    source_dev: Optional[int] = None
    ref = source if source is not None else prefix / BASE
    try:
        if exists(ref):
            source_dev = ref.lstat().st_dev
    except OSError:
        source_dev = None
    try:
        preferred = backup_directory(prefix)
    except OSError:
        preferred = None
    if preferred is not None:
        try:
            info = preferred.lstat()
        except OSError:
            info = None
        if (
            info is not None
            and stat.S_ISDIR(info.st_mode)
            and not reparse_point(info)
            and os.access(preferred, os.W_OK | os.X_OK)
            and (source_dev is None or info.st_dev == source_dev)
        ):
            return preferred
    return _fallback_preserved_directory(prefix)


def _move_to_preserved(
    prefix: Path,
    source: Path,
    *,
    before_move: Optional[Callable[[Path], None]] = None,
) -> Path:
    target_dir = preserved_directory(prefix, source=source)
    destination = target_dir / (PRESERVED_PREFIX + uuid.uuid4().hex)
    try:
        if before_move is not None:
            before_move(destination)
        rename_exclusive(source, destination)
        return destination
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        fallback = _fallback_preserved_directory(prefix)
        if fallback == target_dir:
            raise
        fallback_dest = fallback / (PRESERVED_PREFIX + uuid.uuid4().hex)
        if before_move is not None:
            before_move(fallback_dest)
        rename_exclusive(source, fallback_dest)
        return fallback_dest


def _parent_dirs_between(root_dir: Path, leaf_dir: Path) -> list[Path]:
    dirs: list[Path] = []
    if leaf_dir == root_dir:
        return dirs
    current = root_dir
    for part in leaf_dir.relative_to(root_dir).parts:
        current = current / part
        dirs.append(current)
    return dirs


def _cleanup_empty_dirs_up_to(leaf_dir: Path, stop_dir: Path) -> None:
    current = leaf_dir
    while True:
        try:
            info = current.lstat()
        except OSError:
            if current == stop_dir or not current.is_relative_to(stop_dir):
                break
            current = current.parent
            continue
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
            break
        try:
            current.rmdir()
        except OSError:
            break
        if current == stop_dir:
            break
        current = current.parent


def _launcher_archive_candidates(prefix: Path, backup_id: Optional[str]) -> tuple[Path, ...]:
    if backup_id is None:
        return ()
    backup_subdir = f"{BACKUP_PREFIX}{backup_id}"
    return (
        prefix / BIN_BACKUPS_DIR / backup_subdir / LAUNCHER,
        prefix / LAUNCHER.parent / BIN_BACKUPS_DIR / backup_subdir / LAUNCHER.name,
    )


def _find_launcher_archive(prefix: Path, backup_id: Optional[str]) -> Optional[Path]:
    for cand in _launcher_archive_candidates(prefix, backup_id):
        if exists(cand):
            safe_parent_chain(prefix, cand.parent)
            return cand
    return None


def _cleanup_empty_launcher_archive_dirs(prefix: Path, backup_id: Optional[str]) -> None:
    cands = _launcher_archive_candidates(prefix, backup_id)
    if not cands:
        return
    stop_dirs = (
        prefix / BIN_BACKUPS_DIR,
        prefix / LAUNCHER.parent / BIN_BACKUPS_DIR,
    )
    for cand, stop_dir in zip(cands, stop_dirs):
        if exists(stop_dir):
            with suppress(OSError, InstallError):
                safe_parent_chain(prefix, stop_dir)
                _cleanup_empty_dirs_up_to(cand.parent, stop_dir)


def _cleanup_archive_source_dirs_if_moved(prefix: Path, moved_from: Path) -> None:
    bin_backup_root = prefix / LAUNCHER.parent / BIN_BACKUPS_DIR
    prefix_backup_root = prefix / BIN_BACKUPS_DIR
    for stop_dir in (prefix_backup_root, bin_backup_root):
        if moved_from.is_relative_to(stop_dir):
            with suppress(OSError, InstallError):
                safe_parent_chain(prefix, stop_dir)
                _cleanup_empty_dirs_up_to(moved_from.parent, stop_dir)
            break


def _move_to_on_volume_archive(
    prefix: Path,
    source: Path,
    *,
    primary_root: Path,
    fallback_root: Path,
    subdir_name: str,
    rel_under_archive: Path,
    before_move=None,
) -> Path:
    source_parent = source.parent
    source_dev = source.lstat().st_dev
    cand1_sub = primary_root / subdir_name
    cand1 = cand1_sub / rel_under_archive
    if prefix.lstat().st_dev == source_dev and os.access(prefix, os.W_OK | os.X_OK):
        safe_parent_chain(prefix, cand1.parent)
        created1: list[Path] = []
        try:
            for directory in (primary_root, cand1_sub, *_parent_dirs_between(cand1_sub, cand1.parent)):
                if not exists(directory):
                    directory.mkdir(mode=0o700)
                    if sys.platform != "win32":
                        os.chmod(directory, 0o700)
                    created1.append(directory)
            if before_move is not None:
                before_move(cand1)
            rename_exclusive(source, cand1)
            _fsync_archive_move(cand1.parent, primary_root, source_parent)
            _cleanup_archive_source_dirs_if_moved(prefix, source)
            return cand1
        except OSError as error:
            for directory in reversed(created1):
                with suppress(OSError):
                    directory.rmdir()
            if error.errno not in {errno.EXDEV, errno.EACCES, errno.EPERM, errno.EROFS}:
                raise
        except BaseException:
            for directory in reversed(created1):
                with suppress(OSError):
                    directory.rmdir()
            raise

    cand2_sub = fallback_root / subdir_name
    cand2 = cand2_sub / rel_under_archive.name
    safe_parent_chain(fallback_root.parent, cand2.parent)
    created2: list[Path] = []
    try:
        for directory in (fallback_root, cand2_sub, *_parent_dirs_between(cand2_sub, cand2.parent)):
            if not exists(directory):
                directory.mkdir(mode=0o700)
                if sys.platform != "win32":
                    os.chmod(directory, 0o700)
                created2.append(directory)
        if before_move is not None:
            before_move(cand2)
        rename_exclusive(source, cand2)
        _fsync_archive_move(cand2.parent, fallback_root, source_parent)
        _cleanup_archive_source_dirs_if_moved(prefix, source)
        return cand2
    except BaseException:
        for directory in reversed(created2):
            with suppress(OSError):
                directory.rmdir()
        raise


def _archive_launcher_on_volume(prefix: Path, source: Path, *, backup_id: Optional[str]) -> Path:
    effective_id = backup_id or uuid.uuid4().hex
    return _move_to_on_volume_archive(
        prefix,
        source,
        primary_root=prefix / BIN_BACKUPS_DIR,
        fallback_root=prefix / LAUNCHER.parent / BIN_BACKUPS_DIR,
        subdir_name=f"{BACKUP_PREFIX}{effective_id}",
        rel_under_archive=LAUNCHER,
    )


def _unlink_preserved_roots(prefix: Path) -> tuple[Path, ...]:
    return (
        prefix / BIN_PRESERVED_DIR,
        prefix / LAUNCHER.parent / BIN_PRESERVED_DIR,
        prefix / BASE / PRESERVED_DIR,
    )


def _write_unlink_preserved_notice(prefix: Path, target: Path) -> Path:
    notice = target.parent / UNLINK_PRESERVED_NOTICE
    if exists(notice):
        parsed = _read_unlink_preserved_notice(prefix, notice)
        if parsed != target:
            raise InstallError("启动器归档提示记录指向其他文件：{}".format(notice))
        return notice
    info = target.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or reparse_point(info)
    ):
        raise InstallError("启动器持久归档不是普通文件：{}".format(target))
    _write_atomic_marker(
        notice,
        {
            "schema": 1,
            "path": str(target),
        },
    )
    return notice


def _read_unlink_preserved_notice(prefix: Path, notice: Path) -> Path:
    if notice.name != UNLINK_PRESERVED_NOTICE or not regular(notice):
        raise InstallError("启动器归档提示记录不是普通文件：{}".format(notice))
    try:
        payload = read_json(notice, "启动器归档提示记录")
    except (OSError, InstallError, UnicodeError) as error:
        raise InstallError("启动器归档提示记录损坏：{}（{}）".format(notice, error)) from error
    if not isinstance(payload, dict) or set(payload) != {"schema", "path"}:
        raise InstallError("启动器归档提示记录格式不受支持：{}".format(notice))
    if type(payload.get("schema")) is not int or payload["schema"] != 1:
        raise InstallError("启动器归档提示记录版本不受支持：{}".format(notice))
    raw_target = payload.get("path")
    if not isinstance(raw_target, str) or not raw_target:
        raise InstallError("启动器归档提示记录字段损坏：{}".format(notice))
    target = Path(raw_target)
    valid_root = False
    for root in _unlink_preserved_roots(prefix):
        try:
            relative = target.relative_to(root)
        except ValueError:
            continue
        if (
            len(relative.parts) == 2
            and UNLINK_PRESERVED_UUID_NAME.fullmatch(relative.parts[0]) is not None
            and Path(relative.parts[1]) == Path(LAUNCHER.name)
        ):
            valid_root = True
            break
    if (
        not valid_root
        or not target.is_absolute()
        or ".." in target.parts
        or target.parent != notice.parent
    ):
        raise InstallError("启动器归档提示记录路径越界：{}".format(notice))
    try:
        safe_parent_chain(prefix, target.parent)
        target_info = target.lstat()
    except (OSError, InstallError) as error:
        raise InstallError("启动器归档提示目标不可读取：{}（{}）".format(target, error)) from error
    if (
        not stat.S_ISREG(target_info.st_mode)
        or stat.S_ISLNK(target_info.st_mode)
        or reparse_point(target_info)
    ):
        raise InstallError("启动器归档提示目标身份不一致：{}".format(target))
    return target


def _clear_unlink_preserved_notice(prefix: Path, target: Path) -> None:
    notice = target.parent / UNLINK_PRESERVED_NOTICE
    if not exists(notice):
        return
    if _read_unlink_preserved_notice(prefix, notice) != target:
        raise InstallError("启动器归档提示记录不匹配目标：{}".format(notice))
    _unlink_verified_regular_file(notice, target.parent)
    _fsync_dir_required(target.parent)


def _emit_unlink_preserved_notice(target: Path) -> None:
    print(
        "启动器最后文件名保护副本已保留至：{}".format(target),
        file=sys.stderr,
        flush=True,
    )


def _unlink_preserved_archive_paths(prefix: Path) -> list[Path]:
    targets: list[Path] = []
    for archive_root in _unlink_preserved_roots(prefix):
        if not exists(archive_root):
            continue
        root_info = archive_root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or stat.S_ISLNK(root_info.st_mode)
            or reparse_point(root_info)
        ):
            raise InstallError(
                "启动器持久归档目录不是普通目录：{}".format(archive_root)
            )
        safe_parent_chain(prefix, archive_root)
        for archive_dir in sorted(archive_root.iterdir()):
            if UNLINK_PRESERVED_UUID_NAME.fullmatch(archive_dir.name) is None:
                continue
            info = archive_dir.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or reparse_point(info)
            ):
                continue
            safe_parent_chain(prefix, archive_dir)
            target = archive_dir / LAUNCHER.name
            if regular(target):
                targets.append(target)
    return targets


def _is_unlink_guard_name(name: str) -> bool:
    prefix = ".daily-fortune-unlink-guard-"
    if not name.startswith(prefix):
        return False
    encoded = name[len(prefix):]
    if len(encoded) <= 33 or encoded[32] != "-" or not HEX32_NAME.fullmatch(encoded[:32]):
        return False
    target_name = encoded[33:]
    return (
        target_name == LAUNCHER.name
        or STAGED_LAUNCHER_NAME.fullmatch(target_name) is not None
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
        inner_name == LAUNCHER.name
        or STAGED_LAUNCHER_NAME.fullmatch(inner_name) is not None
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
    candidate_parents = [prefix / LAUNCHER.parent]
    base = prefix / BASE
    if exists(base):
        base_info = base.lstat()
        if (
            not stat.S_ISDIR(base_info.st_mode)
            or stat.S_ISLNK(base_info.st_mode)
            or reparse_point(base_info)
        ):
            raise InstallError("安装管理目录不是普通目录：{}".format(base))
        for entry in base.iterdir():
            if entry.name not in {TRANSACTION, STAGING} and not (
                CLEANUP_UUID_NAME.fullmatch(entry.name)
                or INIT_INSTALL_NAME.fullmatch(entry.name)
                or INIT_CHANGE_NAME.fullmatch(entry.name)
            ):
                continue
            candidate_parents.append(entry / LAUNCHER.parent)
    for retained_root in {
        prefix / BASE / PRESERVED_DIR,
        (prefix / BASE).parent,
    }:
        if not retained_root.is_relative_to(prefix):
            continue
        if not exists(retained_root):
            continue
        root_info = retained_root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or stat.S_ISLNK(root_info.st_mode)
            or reparse_point(root_info)
        ):
            continue
        safe_parent_chain(prefix, retained_root)
        for retained in retained_root.iterdir():
            if PRESERVED_UUID_NAME.fullmatch(retained.name) is None:
                continue
            retained_info = retained.lstat()
            if (
                stat.S_ISDIR(retained_info.st_mode)
                and not stat.S_ISLNK(retained_info.st_mode)
                and not reparse_point(retained_info)
            ):
                candidate_parents.append(retained / LAUNCHER.parent)
    return candidate_parents


def _unlink_guard_paths(prefix: Path) -> list[Path]:
    guards: list[Path] = []
    candidate_parents = _unlink_guard_parent_paths(prefix)
    for parent in candidate_parents:
        if not exists(parent):
            continue
        parent_info = parent.lstat()
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or stat.S_ISLNK(parent_info.st_mode)
            or reparse_point(parent_info)
        ):
            continue
        safe_parent_chain(prefix, parent)
        pending_dirs = [parent]
        seen_dirs: set[tuple[int, int]] = set()
        while pending_dirs:
            directory = pending_dirs.pop()
            directory_info = directory.lstat()
            directory_identity = (
                directory_info.st_dev,
                directory_info.st_ino,
            )
            if directory_identity in seen_dirs:
                continue
            seen_dirs.add(directory_identity)
            for entry in sorted(directory.iterdir()):
                info = entry.lstat()
                if (
                    _is_unlink_guard_name(entry.name)
                    and stat.S_ISREG(info.st_mode)
                    and not stat.S_ISLNK(info.st_mode)
                    and not reparse_point(info)
                ):
                    guards.append(entry)
                    continue
                if (
                    stat.S_ISDIR(info.st_mode)
                    and not stat.S_ISLNK(info.st_mode)
                    and not reparse_point(info)
                    and _unlink_quarantine_guard_name(entry.name) is not None
                ):
                    safe_parent_chain(prefix, entry)
                    pending_dirs.append(entry)
    return guards


def _unlink_quarantine_dirs(prefix: Path) -> list[Path]:
    quarantines: list[Path] = []
    candidate_parents = _unlink_guard_parent_paths(prefix)
    for parent in candidate_parents:
        if not exists(parent):
            continue
        parent_info = parent.lstat()
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or stat.S_ISLNK(parent_info.st_mode)
            or reparse_point(parent_info)
        ):
            continue
        safe_parent_chain(prefix, parent)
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
                if (
                    stat.S_ISDIR(info.st_mode)
                    and not stat.S_ISLNK(info.st_mode)
                    and not reparse_point(info)
                    and _unlink_quarantine_guard_name(entry.name) is not None
                ):
                    safe_parent_chain(prefix, entry)
                    quarantines.append(entry)
                    pending_dirs.append(entry)
    return quarantines


def _cleanup_empty_unlink_quarantines(prefix: Path) -> bool:
    all_cleared = True
    for quarantine in sorted(
        _unlink_quarantine_dirs(prefix),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        try:
            quarantine.rmdir()
            _fsync_dir_required(quarantine.parent)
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
        except InstallError as error:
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
                (info.st_dev, info.st_ino) != (expected_dev, expected_ino)
                or (target_info.st_dev, target_info.st_ino)
                != (expected_dev, expected_ino)
            ):
                raise InstallError("保护名路径已被替换")
            raw = guard.read_bytes()
            rel_path = guard.relative_to(prefix)
            item = _VerifiedFile(
                rel=rel_path.as_posix(),
                rel_path=rel_path,
                dev=info.st_dev,
                ino=info.st_ino,
                size=info.st_size,
                mtime_ns=info.st_mtime_ns,
                ctime_ns=info.st_ctime_ns,
                expected_kind="file",
                expected_hash=digest(raw),
            )
            issue = _unlink_verified_file_unprotected(prefix, item)
        except (OSError, InstallError, UnicodeError) as error:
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
                _fsync_dir_required(current.parent)
            except FileNotFoundError:
                pass
            except OSError:
                break
            current = current.parent
    return all_cleared


def _recover_unlink_preserved_notices(prefix: Path) -> None:
    if sys.platform == "win32" or not exists(prefix):
        return
    handled: set[Path] = set()
    ready_to_clear: list[tuple[Path, bool]] = []
    for target in _unlink_preserved_archive_paths(prefix):
        notice = target.parent / UNLINK_PRESERVED_NOTICE
        if not exists(notice):
            continue
        parsed = _read_unlink_preserved_notice(prefix, notice)
        _emit_unlink_preserved_notice(parsed)
        handled.add(parsed)
        ready_to_clear.append(
            (parsed, _cleanup_matching_unlink_guards(prefix, parsed))
        )

    for target in _unlink_preserved_archive_paths(prefix):
        if target in handled or exists(target.parent / UNLINK_PRESERVED_NOTICE):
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
        raise InstallError("Windows 不使用同卷最后文件名保护。")
    bin_root = prefix / LAUNCHER.parent
    base_root = prefix / BASE
    try:
        source_info = source.lstat()
    except OSError as error:
        raise InstallError("无法读取启动器最后文件名保护源：{}".format(source)) from error
    if (
        not stat.S_ISREG(source_info.st_mode)
        or stat.S_ISLNK(source_info.st_mode)
        or reparse_point(source_info)
    ):
        raise InstallError("启动器最后文件名保护源不是普通文件：{}".format(source))
    candidates: list[tuple[Path, Path]] = [(prefix, prefix / BIN_PRESERVED_DIR)]
    if source.is_relative_to(bin_root):
        candidates.append((bin_root, bin_root / BIN_PRESERVED_DIR))
    elif source.is_relative_to(base_root):
        candidates.append((base_root, base_root / PRESERVED_DIR))
    else:
        raise InstallError("启动器保护名不在受管同卷目录内：{}".format(source))
    trusted_parent: Optional[Path] = None
    archive_root: Optional[Path] = None
    for candidate_parent, candidate_root in candidates:
        with suppress(OSError):
            parent_info = candidate_parent.lstat()
            if (
                stat.S_ISDIR(parent_info.st_mode)
                and not reparse_point(parent_info)
                and parent_info.st_dev == source_info.st_dev
                and os.access(candidate_parent, os.W_OK | os.X_OK)
            ):
                trusted_parent = candidate_parent
                archive_root = candidate_root
                break
    if trusted_parent is None or archive_root is None:
        raise InstallError("找不到启动器保护名的同卷保留目录：{}".format(source))
    safe_parent_chain(prefix, trusted_parent)
    if exists(archive_root):
        archive_info = archive_root.lstat()
        if (
            not stat.S_ISDIR(archive_info.st_mode)
            or stat.S_ISLNK(archive_info.st_mode)
            or reparse_point(archive_info)
        ):
            raise InstallError("启动器保留目录不是普通目录或为符号链接：{}".format(archive_root))
    else:
        archive_root.mkdir(mode=0o700)
    archive_dir = archive_root / f"{UNLINK_PRESERVED_PREFIX}{uuid.uuid4().hex}"
    archive_dir.mkdir(mode=0o700)
    target = archive_dir / LAUNCHER.name
    try:
        os.link(source, target)
        linked_info = target.lstat()
        if (
            linked_info.st_dev != source_info.st_dev
            or linked_info.st_ino != source_info.st_ino
        ):
            raise InstallError("启动器最后文件名保护副本身份不一致：{}".format(target))
        _fsync_archive_move(target.parent, archive_root, source.parent)
        _write_unlink_preserved_notice(prefix, target)
        _emit_unlink_preserved_notice(target)
        return target
    except BaseException:
        with suppress(OSError):
            if not any(archive_dir.iterdir()):
                archive_dir.rmdir()
        raise


def _recover_quarantined_bin_target(prefix: Path, target: Path) -> Optional[str]:
    if sys.platform == "win32" or not exists(target.parent):
        return None
    try:
        safe_parent_chain(prefix, target.parent)
        parent_info = target.parent.lstat()
    except (OSError, InstallError) as error:
        return str(error)
    if (
        not stat.S_ISDIR(parent_info.st_mode)
        or stat.S_ISLNK(parent_info.st_mode)
        or reparse_point(parent_info)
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
            or reparse_point(entry_info)
        ):
            continue
        safe_parent_chain(prefix, entry)
        quarantined = entry / target.name
        if exists(quarantined) and not exists(target):
            try:
                qinfo = quarantined.lstat()
                if (
                    stat.S_ISREG(qinfo.st_mode)
                    and not stat.S_ISLNK(qinfo.st_mode)
                    and not reparse_point(qinfo)
                ):
                    rename_exclusive(quarantined, target)
                    _fsync_dir_required(target.parent)
                    _fsync_dir_required(entry)
            except FileExistsError:
                pass
            except (OSError, InstallError) as error:
                return str(error)
        try:
            entry.rmdir()
            _fsync_dir_required(target.parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                continue
            return str(error)
        except InstallError as error:
            return str(error)
    return None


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
            safe_parent_chain(prefix, guard_parent)
            info = guard.lstat()
        except FileNotFoundError:
            return None
        except (OSError, InstallError) as error:
            return str(error)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or reparse_point(info)
        ):
            return str(guard)
        try:
            raw = guard.read_bytes()
        except OSError as error:
            return str(error)
        actual_hash = digest(raw)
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
                info = guard.lstat()
                actual_hash = digest(guard.read_bytes())
            except FileNotFoundError:
                if preserved is not None:
                    _clear_unlink_preserved_notice(prefix, preserved)
                return None
            except (OSError, InstallError) as error:
                return str(error)
        try:
            rel_path = guard.relative_to(prefix)
        except ValueError:
            return str(guard)
        item = _VerifiedFile(
            rel=rel_path.as_posix(),
            rel_path=rel_path,
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=actual_hash,
        )
        issue = _unlink_verified_file_unprotected(prefix, item)
        if issue is not None:
            return issue
        _fsync_dir_required(guard_parent)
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
                and not reparse_point(info)
            )
            if is_dir:
                inner_name = _bin_unlink_quarantine_inner_name(entry.name)
                if inner_name is not None and (
                    target_name is None
                    or inner_name == target_name
                    or _is_unlink_guard_for_target(inner_name, target_name)
                ):
                    safe_parent_chain(prefix, entry)
                    quarantine_dirs.append(entry)
                    pending_dirs.append(entry)
                continue
            if (
                stat.S_ISREG(info.st_mode)
                and not stat.S_ISLNK(info.st_mode)
                and not reparse_point(info)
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
    if sys.platform == "win32" or not exists(target.parent):
        return None
    parent = target.parent
    try:
        safe_parent_chain(prefix, parent)
        parent_info = parent.lstat()
    except (OSError, InstallError) as error:
        return str(error)
    if (
        not stat.S_ISDIR(parent_info.st_mode)
        or stat.S_ISLNK(parent_info.st_mode)
        or reparse_point(parent_info)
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
            _fsync_dir_required(quarantine.parent)
        except FileNotFoundError:
            continue
        except OSError as error:
            if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                issues.append(str(error))
        except InstallError as error:
            issues.append(str(error))
    return "、".join(issues) if issues else None


def _cleanup_orphan_bin_unlink_artifacts(prefix: Path) -> None:
    if sys.platform == "win32" or not exists(prefix):
        return
    bin_dir = prefix / LAUNCHER.parent
    if not exists(bin_dir):
        return
    bin_info = bin_dir.lstat()
    if (
        not stat.S_ISDIR(bin_info.st_mode)
        or stat.S_ISLNK(bin_info.st_mode)
        or reparse_point(bin_info)
    ):
        raise InstallError("安装命令目录不是普通目录：{}".format(bin_dir))
    safe_parent_chain(prefix, bin_dir)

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
            _fsync_dir_required(quarantine.parent)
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
        except InstallError as error:
            print(
                "空启动器隔离目录暂未同步：{}（{}）".format(quarantine, error),
                file=sys.stderr,
                flush=True,
            )


def _archive_preserved_on_source_volume(
    prefix: Path,
    source: Path,
    rel_under_pending: Path,
    *,
    before_move=None,
) -> Path:
    for preserved_root in (prefix / BIN_PRESERVED_DIR, prefix / LAUNCHER.parent / BIN_PRESERVED_DIR):
        if source.is_relative_to(preserved_root):
            safe_parent_chain(preserved_root.parent, source.parent)
            if before_move is not None:
                before_move(source)
            return source
    bin_dir = prefix / LAUNCHER.parent
    fallback_root = (
        bin_dir / BIN_PRESERVED_DIR
        if source.is_relative_to(bin_dir)
        else source.parent / BIN_PRESERVED_DIR
    )
    return _move_to_on_volume_archive(
        prefix,
        source,
        primary_root=prefix / BIN_PRESERVED_DIR,
        fallback_root=fallback_root,
        subdir_name=f"{PRESERVED_PREFIX}{uuid.uuid4().hex}",
        rel_under_archive=rel_under_pending,
        before_move=before_move,
    )


def _preserved_source_allowed_roots(prefix: Path) -> tuple[Path, ...]:
    roots: list[Path] = []
    fallback_dir = prefix / BASE / PRESERVED_DIR
    roots.append(fallback_dir)
    with suppress(OSError):
        backup_root = backup_directory(prefix)
        if backup_root not in roots:
            roots.append(backup_root)
    return tuple(roots)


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
    if slot != LAUNCHER.as_posix():
        return None
    if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        return None
    if not isinstance(archive_str, str) or not archive_str:
        return None
    archive_path = Path(archive_str)
    if not archive_path.is_absolute() or ".." in archive_path.parts:
        return None
    launcher_parts = LAUNCHER.parts
    try:
        resolved_prefix = prefix.resolve()
    except OSError:
        return None
    for root_cand in _preserved_source_allowed_roots(prefix):
        try:
            rel = archive_path.relative_to(root_cand)
        except ValueError:
            continue
        if (
            len(rel.parts) == 1 + len(launcher_parts)
            and PRESERVED_UUID_NAME.fullmatch(rel.parts[0]) is not None
            and Path(*rel.parts[1:]) == LAUNCHER
        ):
            try:
                resolved_archive = archive_path.resolve(strict=False)
                resolved_root = root_cand.resolve()
                safe_parent_chain(prefix, archive_path.parent)
            except (OSError, RuntimeError, InstallError):
                return None
            if (
                not resolved_archive.is_relative_to(resolved_prefix)
                or not resolved_archive.is_relative_to(resolved_root)
            ):
                return None
            return archive_path, expected_hash, slot, root_cand
    return None


def _parse_preserved_source_record(prefix: Path, path: Path) -> Optional[tuple[Path, str, str, Path]]:
    if path.name != PRESERVED_SOURCE_RECORD or not regular(path):
        return None
    try:
        data = read_json(path, "跨卷恢复归档记录")
    except (OSError, InstallError, UnicodeError):
        return None
    return _parse_preserved_source_payload(prefix, data)


def _unlink_verified_regular_file(path: Path, root: Path) -> None:
    if not regular(path):
        raise InstallError("记录文件不是普通文件或为符号链接，已停止：{}".format(path))
    info = path.lstat()
    raw = path.read_bytes()
    rel_path = path.relative_to(root)
    item = _VerifiedFile(
        rel=rel_path.as_posix(),
        rel_path=rel_path,
        dev=info.st_dev,
        ino=info.st_ino,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
        expected_kind="file",
        expected_hash=digest(raw),
    )
    issue = _unlink_verified_file(root, item, verify_identity=True)
    if issue is not None:
        raise InstallError("记录文件校验失败或无法清理：{}".format(path))
    _fsync_dir_required(path.parent)


def _recover_preserved_source_record_temp(
    prefix: Path,
    pending: Path,
    source: Path,
    expected_hash: str,
) -> None:
    record = pending / PRESERVED_SOURCE_RECORD
    temp = pending / PRESERVED_SOURCE_TEMP_RECORD
    if not exists(temp):
        return
    safe_parent_chain(prefix, pending)
    if not regular(temp):
        raise InstallError("跨卷恢复归档临时记录不是普通文件，已停止：{}".format(temp))
    raw = temp.read_bytes()
    if not raw:
        _unlink_verified_regular_file(temp, pending)
        return
    try:
        payload = _load_json_bytes(raw, "跨卷恢复归档临时记录")
    except (OSError, InstallError, UnicodeError):
        if _matches_file_digest(source, expected_hash):
            _unlink_verified_regular_file(temp, pending)
            return
        raise InstallError("跨卷恢复归档临时记录损坏：{}".format(temp))
    if _parse_preserved_source_payload(prefix, payload) is None:
        if _matches_file_digest(source, expected_hash):
            _unlink_verified_regular_file(temp, pending)
            return
        raise InstallError("跨卷恢复归档临时记录格式不受支持：{}".format(temp))
    if exists(record):
        if regular(record) and record.read_bytes() == raw:
            _unlink_verified_regular_file(temp, pending)
            return
        raise InstallError("跨卷恢复归档记录与临时记录冲突：{}".format(record))
    rename_exclusive(temp, record)
    _fsync_dir_required(pending)


def _write_preserved_source_record(prefix: Path, pending: Path, payload: dict[str, object]) -> None:
    record = pending / PRESERVED_SOURCE_RECORD
    temp = pending / PRESERVED_SOURCE_TEMP_RECORD
    write_new(temp, _encode_marker(payload), 0o600, sync=True)
    try:
        rename_exclusive(temp, record)
        _fsync_dir_required(pending)
    except BaseException:
        if exists(temp):
            with suppress(OSError, InstallError):
                _unlink_verified_regular_file(temp, pending)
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
    if exists(temp):
        if not regular(temp):
            raise InstallError("{}临时记录不是普通文件：{}".format(label, temp))
        raw = temp.read_bytes()
        if raw:
            try:
                loaded_temp = _load_json_bytes(raw, "{}临时记录".format(label))
            except (OSError, InstallError, UnicodeError):
                if raw.lstrip().startswith(b"["):
                    loaded_temp = None
                else:
                    raise InstallError("{}临时记录损坏：{}".format(label, temp))
            if loaded_temp is None:
                _unlink_verified_regular_file(temp, archive_root)
            elif not isinstance(loaded_temp, list) or not all(
                isinstance(item, str) for item in loaded_temp
            ):
                raise InstallError("{}临时记录格式不受支持：{}".format(label, temp))
            else:
                temp_entries = list(loaded_temp)
                _unlink_verified_regular_file(temp, archive_root)
        else:
            _unlink_verified_regular_file(temp, archive_root)
    entries: list[str] = []
    if exists(rec_path) and regular(rec_path):
        loaded = read_json(rec_path, "{}记录".format(label))
        if not isinstance(loaded, list) or not all(isinstance(item, str) for item in loaded):
            raise InstallError("{}记录格式不受支持：{}".format(label, rec_path))
        entries = list(loaded)
    entries.extend(item for item in temp_entries if item not in entries)
    ext_str = str(ext_path)
    if ext_str not in entries:
        entries.append(ext_str)
    _fsync_dir_required(archive_root.parent)
    write_new(temp, json.dumps(entries, ensure_ascii=False).encode("utf-8"), 0o600, sync=True)
    try:
        os.replace(temp, rec_path)
        _fsync_dir_required(archive_root)
    except BaseException:
        with suppress(OSError):
            if exists(temp):
                temp.unlink()
        raise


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
    if not exists(rec_path):
        entries: list[Path] = []
    else:
        entries = _read_preserved_path_record(archive_root, record_name, label)
    if exists(temp):
        if not regular(temp):
            raise InstallError("{}临时记录不是普通文件：{}".format(label, temp))
        raw = temp.read_bytes()
        try:
            loaded = _load_json_bytes(raw, "{}临时记录".format(label))
        except (OSError, InstallError, UnicodeError):
            loaded = None
        if isinstance(loaded, list) and all(
            isinstance(item, str) and item for item in loaded
        ):
            entries = [Path(item) for item in loaded]
        _unlink_verified_regular_file(temp, archive_root)
    remaining = [str(path) for path in entries if path != ext_path]
    if len(remaining) == len(entries):
        return
    write_new(
        temp,
        json.dumps(remaining, ensure_ascii=False).encode("utf-8"),
        0o600,
        sync=True,
    )
    try:
        os.replace(temp, rec_path)
        _fsync_dir_required(archive_root)
    except BaseException:
        with suppress(OSError):
            if exists(temp):
                temp.unlink()
        raise


def _record_external_preserved(archive_root: Path, ext_path: Path) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=EXTERNAL_PRESERVED_RECORD,
        temp_name=EXTERNAL_PRESERVED_TEMP_RECORD,
        label="外部保留路径",
    )


def _record_historical_external_preserved(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=HISTORICAL_EXTERNAL_PRESERVED_RECORD,
        temp_name=HISTORICAL_EXTERNAL_PRESERVED_TEMP_RECORD,
        label="历史保留路径",
    )


def _record_historical_external_pending(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=HISTORICAL_EXTERNAL_PENDING_RECORD,
        temp_name=HISTORICAL_EXTERNAL_PENDING_TEMP_RECORD,
        label="历史保留待提示路径",
    )


def _record_historical_external_reported(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _record_preserved_path(
        archive_root,
        ext_path,
        record_name=HISTORICAL_EXTERNAL_REPORTED_RECORD,
        temp_name=HISTORICAL_EXTERNAL_REPORTED_TEMP_RECORD,
        label="历史保留已提示路径",
    )


def _remove_historical_external_pending(
    archive_root: Path,
    ext_path: Path,
) -> None:
    _remove_preserved_path(
        archive_root,
        ext_path,
        record_name=HISTORICAL_EXTERNAL_PENDING_RECORD,
        temp_name=HISTORICAL_EXTERNAL_PENDING_TEMP_RECORD,
        label="历史保留待提示路径",
    )


def _read_preserved_path_record(
    archive_root: Path,
    record_name: str,
    label: str,
) -> list[Path]:
    path = archive_root / record_name
    if not exists(path):
        return []
    if not regular(path):
        raise InstallError("{}记录不是普通文件：{}".format(label, path))
    loaded = read_json(path, "{}记录".format(label))
    if not isinstance(loaded, list) or not all(
        isinstance(item, str) and item for item in loaded
    ):
        raise InstallError("{}记录格式不受支持：{}".format(label, path))
    return [Path(item) for item in loaded]


def _validated_preserved_path(prefix: Path, candidate: Path) -> Optional[Path]:
    if (
        not candidate.is_absolute()
        or ".." in candidate.parts
        or not candidate.is_relative_to(prefix)
        or not exists(candidate)
    ):
        return None
    try:
        resolved_prefix = prefix.resolve()
        if not candidate.resolve().is_relative_to(resolved_prefix):
            return None
        safe_parent_chain(prefix, candidate.parent)
    except (OSError, RuntimeError, InstallError):
        return None
    return candidate if regular(candidate) else None


def _conflict_delivery_directory(prefix: Path) -> Path:
    directory = prefix / BASE / PRESERVED_DIR
    safe_parent_chain(prefix, directory.parent)
    if exists(directory):
        info = directory.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or reparse_point(info)
        ):
            raise InstallError(
                "冲突提示记录目录不是普通目录：{}".format(directory)
            )
    else:
        directory.mkdir(mode=0o700)
        if sys.platform != "win32":
            os.chmod(directory, 0o700)
        _fsync_dir_required(directory.parent)
    return directory


def _read_conflict_delivery_entries(
    prefix: Path,
    record_name: str,
    label: str,
) -> list[dict[str, object]]:
    # Reading must never create the delivery directory on clean maintenance runs.
    if not exists(prefix / BASE / PRESERVED_DIR / record_name):
        return []
    directory = _conflict_delivery_directory(prefix)
    return_path = directory / record_name
    if not exists(return_path):
        return []
    if not regular(return_path):
        raise InstallError("{}不是普通文件：{}".format(label, return_path))
    loaded = read_json(return_path, label)
    if not isinstance(loaded, dict) or set(loaded) != {"schema", "entries"}:
        raise InstallError("{}格式不受支持：{}".format(label, return_path))
    schema = loaded.get("schema")
    if type(schema) is not int or schema not in {1, 2}:
        raise InstallError("{}版本不受支持：{}".format(label, return_path))
    entries = loaded["entries"]
    if not isinstance(entries, list):
        raise InstallError("{}条目损坏：{}".format(label, return_path))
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
            raise InstallError("{}条目格式不受支持：{}".format(label, return_path))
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
            raise InstallError("{}条目字段损坏：{}".format(label, return_path))
        if relative is not None:
            rel_path = Path(relative)
            if (
                not relative
                or rel_path.is_absolute()
                or ".." in rel_path.parts
            ):
                raise InstallError("{}相对路径越界：{}".format(label, return_path))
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
                or role not in CONFLICT_ROLES
                or not isinstance(slot, (str, type(None)))
                or not (
                    original_hash is None
                    or (
                        isinstance(original_hash, str)
                        and re.fullmatch(r"[0-9a-f]{64}", original_hash) is not None
                    )
                )
            ):
                raise InstallError("{}条目字段损坏：{}".format(label, return_path))
            if retained_root is not None:
                retained_path = Path(retained_root)
                if not retained_root or not retained_path.is_absolute() or ".." in retained_path.parts:
                    raise InstallError("{}事务根路径越界：{}".format(label, return_path))
            if slot is not None:
                slot_path = Path(slot)
                if not slot or slot_path.is_absolute() or ".." in slot_path.parts:
                    raise InstallError("{}槽位路径越界：{}".format(label, return_path))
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
    if exists(temporary):
        if not regular(temporary):
            raise InstallError("{}临时记录不是普通文件：{}".format(label, temporary))
        _unlink_verified_regular_file(temporary, directory)
    write_new(temporary, data, 0o600, sync=True)
    try:
        os.replace(temporary, destination)
        _fsync_dir_required(directory)
    except BaseException:
        with suppress(OSError):
            if exists(temporary):
                temporary.unlink()
        raise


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
    marker = root / ".preserved-concurrent-edit" / CONFLICT_DELIVERY_TX_RECORD
    try:
        if not exists(marker) or not regular(marker):
            return None
        loaded = read_json(marker, "冲突事务标识")
    except (OSError, InstallError, UnicodeError):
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
    journal: "Optional[_Journal]" = None,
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
        with suppress(OSError, InstallError, UnicodeError):
            transaction_id = _parse_journal(pending).backup_id
    if transaction_id is None:
        transaction_id = uuid.uuid4().hex
    if write_marker and exists(pending):
        conflict_root = pending / ".preserved-concurrent-edit"
        safe_parent_chain(pending, conflict_root)
        if not exists(conflict_root):
            conflict_root.mkdir(mode=0o700)
            if sys.platform != "win32":
                os.chmod(conflict_root, 0o700)
        marker = conflict_root / CONFLICT_DELIVERY_TX_RECORD
        temporary = conflict_root / CONFLICT_DELIVERY_TX_TEMP_RECORD
        if exists(temporary):
            if not regular(temporary):
                raise InstallError("冲突事务标识临时记录不是普通文件：{}".format(temporary))
            temporary.unlink()
        write_new(
            temporary,
            json.dumps({"schema": 1, "transaction_id": transaction_id}).encode("utf-8"),
            0o600,
            sync=True,
        )
        try:
            os.replace(temporary, marker)
            _fsync_dir_required(conflict_root)
        except BaseException:
            with suppress(OSError):
                if exists(temporary):
                    temporary.unlink()
            raise
    return transaction_id


_ARCHIVE_COLLISION_SUFFIX = re.compile(r"-[0-9a-f]{32}\Z")


def _matches_receipt_bytes(raw: bytes, old_files: dict[str, str]) -> bool:
    if len(raw) > 1024 * 1024:
        return False
    try:
        return _checked_receipt_object(_load_json_bytes(raw, "安装清单")) == old_files
    except (OSError, InstallError, UnicodeError, ValueError):
        return False


def _matches_canonical_receipt_hash(raw: bytes, expected_canonical_hash: str) -> bool:
    if len(raw) > 1024 * 1024:
        return False
    try:
        files = _checked_receipt_object(_load_json_bytes(raw, "安装清单"))
    except (OSError, InstallError, UnicodeError, ValueError):
        return False
    return digest(receipt_bytes(files)) == expected_canonical_hash


def _managed_slot_for_archived_relative(
    rel: Path,
    old_files: Optional[dict[str, str]] = None,
) -> Optional[str]:
    launcher_key = LAUNCHER.as_posix()
    receipt_key = RECEIPT.as_posix()

    def match_slot(cand: Path) -> Optional[str]:
        if old_files is not None:
            if cand == LAUNCHER and launcher_key in old_files:
                return launcher_key
            if cand in {Path(RECEIPT.name), RECEIPT}:
                return receipt_key
            base_cand = (BASE / cand).as_posix()
            if base_cand in old_files:
                return base_cand
            direct_cand = cand.as_posix()
            if direct_cand in old_files:
                return direct_cand
            return None
        if cand == LAUNCHER:
            return launcher_key
        if cand in {Path(RECEIPT.name), RECEIPT}:
            return receipt_key
        if cand.is_relative_to(Path(APP.name)):
            return (BASE / cand).as_posix()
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
    receipt_key = RECEIPT.as_posix()
    launcher_key = LAUNCHER.as_posix()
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
        path.name == LAUNCHER.name
        or (
            _ARCHIVE_COLLISION_SUFFIX.search(path.name) is not None
            and _ARCHIVE_COLLISION_SUFFIX.sub("", path.name) == LAUNCHER.name
        )
    ):
        slot = launcher_key
    if slot is None:
        return "unknown", None, None
    read_fallback_role = "current_edit" if is_live else "preserved_edit"
    original_hash: Optional[str] = (
        digest(receipt_bytes(old_files))
        if slot == receipt_key
        else old_files.get(slot)
    )
    if raw is None:
        try:
            if not regular(path):
                return read_fallback_role, slot, original_hash
            data = path.read_bytes()
        except OSError:
            return read_fallback_role, slot, original_hash
    else:
        data = raw
    if slot == receipt_key:
        matches_original = _matches_receipt_bytes(data, old_files)
    else:
        matches_original = original_hash is not None and digest(data) == original_hash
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
        file_hash = digest(raw)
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
                and slot != RECEIPT.as_posix()
                and file_hash != original_hash
            ):
                if role == "original_reference":
                    role = "preserved_edit"
                elif role == "current_reference":
                    role = "current_edit"
            elif (
                isinstance(original_hash, str)
                and slot == RECEIPT.as_posix()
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
        CONFLICT_DELIVERY_PENDING_RECORD,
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
        CONFLICT_DELIVERY_PENDING_RECORD,
        CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
        merged,
        "冲突待提示记录",
    )
    return entries


def _bind_conflict_delivery_destination(
    prefix: Path,
    destination: Path,
    transaction_id: str,
) -> None:
    if not exists(prefix / BASE / PRESERVED_DIR / CONFLICT_DELIVERY_PENDING_RECORD):
        return
    entries = _read_conflict_delivery_entries(
        prefix,
        CONFLICT_DELIVERY_PENDING_RECORD,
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
            CONFLICT_DELIVERY_PENDING_RECORD,
            CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
            entries,
            "冲突待提示记录",
        )


def _retained_conflict_roots(prefix: Path) -> list[Path]:
    roots: list[Path] = []
    base = prefix / BASE
    root_candidates = {
        base,
        prefix / BASE / PRESERVED_DIR,
        prefix / BASE / BACKUPS,
        base.parent,
    }
    for root in sorted(root_candidates, key=str):
        if not root.is_relative_to(prefix) or not exists(root):
            continue
        with suppress(OSError, InstallError):
            safe_parent_chain(prefix, root)
            info = root.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or reparse_point(info)
            ):
                continue
            for entry in root.iterdir():
                if entry == base or (
                    CLEANUP_UUID_NAME.fullmatch(entry.name) is not None
                    or PRESERVED_UUID_NAME.fullmatch(entry.name) is not None
                    or entry.name == TRANSACTION
                ):
                    entry_info = entry.lstat()
                    if (
                        stat.S_ISDIR(entry_info.st_mode)
                        and not stat.S_ISLNK(entry_info.st_mode)
                        and not reparse_point(entry_info)
                    ):
                        roots.append(entry)
    return roots


@dataclass(frozen=True)
class _ConflictDeliveryResolution:
    status: str  # matched | changed | restored_original | unverified_legacy | unverified_legacy_mismatch | ambiguous | missing
    path: Optional[Path] = None
    candidates: tuple[Path, ...] = ()
    observed_hash: Optional[str] = None


def _root_owned_by_transaction(prefix: Path, root: Path, transaction_id: str) -> bool:
    try:
        safe_parent_chain(prefix, root)
        info = root.lstat()
    except (OSError, InstallError):
        return False
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
        return False
    return _read_conflict_transaction_id(root) == transaction_id


def _entry_role_inconsistent_with_hash(entry: dict[str, object]) -> bool:
    original_hash = entry.get("original_hash")
    return (
        entry.get("role") in {"original_reference", "current_reference"}
        and isinstance(original_hash, str)
        and entry.get("slot") != RECEIPT.as_posix()
        and str(entry["hash"]) != original_hash
    )


def _resolve_conflict_delivery_entry(
    prefix: Path,
    entry: dict[str, object],
) -> _ConflictDeliveryResolution:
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
                and exists(retained_root)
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
            return _ConflictDeliveryResolution("missing", missing_path)
        if len(owned_roots) > 1:
            candidates = tuple(
                root / relative for root in owned_roots if exists(root / relative)
            )
            return _ConflictDeliveryResolution(
                "ambiguous",
                candidates=candidates or tuple(owned_roots),
            )
        candidate = owned_roots[0] / relative
        resolved = _validated_preserved_path(prefix, candidate)
        if resolved is None:
            return _ConflictDeliveryResolution("missing", candidate)
        if _entry_role_inconsistent_with_hash(entry):
            return _ConflictDeliveryResolution("changed", resolved)
        if _matches_file_digest(resolved, expected_hash):
            return _ConflictDeliveryResolution("matched", resolved)
        return _ConflictDeliveryResolution("changed", resolved)

    if isinstance(transaction_id, str):
        resolved = _validated_preserved_path(prefix, original)
        if resolved is None:
            return _ConflictDeliveryResolution("missing", original)
        try:
            live_bytes = resolved.read_bytes()
        except OSError:
            return _ConflictDeliveryResolution("missing", original)
        if _entry_role_inconsistent_with_hash(entry):
            return _ConflictDeliveryResolution("changed", resolved)
        role = entry.get("role")
        if (
            entry.get("slot") == RECEIPT.as_posix()
            and role == "current_reference"
            and isinstance(original_hash, str)
        ):
            if _matches_canonical_receipt_hash(live_bytes, original_hash):
                return _ConflictDeliveryResolution("matched", resolved)
            return _ConflictDeliveryResolution("changed", resolved)
        live_hash = digest(live_bytes)
        if live_hash == expected_hash:
            return _ConflictDeliveryResolution("matched", resolved)
        if role == "current_edit" and isinstance(original_hash, str):
            if entry.get("slot") == RECEIPT.as_posix():
                if _matches_canonical_receipt_hash(live_bytes, original_hash):
                    return _ConflictDeliveryResolution("restored_original", resolved)
            elif live_hash == original_hash:
                return _ConflictDeliveryResolution("restored_original", resolved)
        return _ConflictDeliveryResolution("changed", resolved)

    resolved = _validated_preserved_path(prefix, original)
    if resolved is not None:
        if _matches_file_digest(resolved, expected_hash):
            return _ConflictDeliveryResolution("matched", resolved)
        return _ConflictDeliveryResolution("changed", resolved)
    if not isinstance(relative_raw, str) or not relative_raw:
        return _ConflictDeliveryResolution("missing", original)
    relative = Path(relative_raw)
    candidate_roots: list[tuple[Path, Optional[Path]]] = []
    seen_roots: set[Path] = set()
    base = prefix / BASE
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
            or exists(retained_root / ".preserved-concurrent-edit")
            or (
                PRESERVED_UUID_NAME.fullmatch(retained_root.name) is not None
                and exists(retained_root / JOURNAL)
            )
        ):
            candidate_roots.append((retained_root, found))
    if not candidate_roots:
        return _ConflictDeliveryResolution("missing", original)
    if len(candidate_roots) > 1:
        candidates = tuple(
            found
            if found is not None
            else (
                root / relative
                if exists(root / relative)
                else (
                    root / ".preserved-concurrent-edit"
                    if exists(root / ".preserved-concurrent-edit")
                    else root
                )
            )
            for root, found in candidate_roots
        )
        return _ConflictDeliveryResolution("ambiguous", candidates=candidates)
    only_root, only_found = candidate_roots[0]
    if only_found is None:
        return _ConflictDeliveryResolution("missing", only_root / relative)
    try:
        if not regular(only_found):
            return _ConflictDeliveryResolution("missing", only_found)
        observed_hash = digest(only_found.read_bytes())
    except OSError:
        return _ConflictDeliveryResolution("missing", only_found)
    if observed_hash == expected_hash:
        return _ConflictDeliveryResolution(
            "unverified_legacy",
            only_found,
            observed_hash=observed_hash,
        )
    return _ConflictDeliveryResolution(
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
        / BASE
        / PRESERVED_DIR
        / CONFLICT_DELIVERY_PENDING_RECORD
    )
    reported_path = (
        prefix
        / BASE
        / PRESERVED_DIR
        / CONFLICT_DELIVERY_REPORTED_RECORD
    )
    if not exists(pending_path):
        if exists(reported_path):
            _unlink_verified_regular_file(
                reported_path,
                reported_path.parent,
            )
        return
    if exists(prefix / BASE / TRANSACTION):
        return
    pending = _read_conflict_delivery_entries(
        prefix,
        CONFLICT_DELIVERY_PENDING_RECORD,
        "冲突待提示记录",
    )
    if not pending:
        if exists(reported_path):
            _unlink_verified_regular_file(
                reported_path,
                reported_path.parent,
            )
        _unlink_verified_regular_file(pending_path, pending_path.parent)
        return
    reported = _read_conflict_delivery_entries(
        prefix,
        CONFLICT_DELIVERY_REPORTED_RECORD,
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
        CONFLICT_DELIVERY_REPORTED_RECORD,
        CONFLICT_DELIVERY_REPORTED_TEMP_RECORD,
        reported,
        "冲突已提示记录",
    )
    if unresolved:
        _write_conflict_delivery_entries(
            prefix,
            CONFLICT_DELIVERY_PENDING_RECORD,
            CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
            unresolved,
            "冲突待提示记录",
        )
        return
    _unlink_verified_regular_file(reported_path, reported_path.parent)
    _unlink_verified_regular_file(pending_path, pending_path.parent)


def _read_external_preserved_records(
    prefix: Path,
    root: Path,
    *,
    unattributed_historical: Optional[list[Path]] = None,
    historical_conflicts: Optional[list[Path]] = None,
) -> list[Path]:
    rec_path = root / ".preserved-concurrent-edit" / EXTERNAL_PRESERVED_RECORD
    loaded: list[object] = []
    if exists(rec_path) and regular(rec_path):
        try:
            parsed = read_json(rec_path, "外部保留路径记录")
            if isinstance(parsed, list):
                loaded = parsed
        except (OSError, InstallError, UnicodeError):
            pass
    historical_paths: set[Path] = set()
    historical_output = unattributed_historical
    conflict_root = root / ".preserved-concurrent-edit"
    current_historical_paths = set(
        _read_preserved_path_record(
            conflict_root,
            HISTORICAL_EXTERNAL_PRESERVED_RECORD,
            "历史保留路径",
        )
    )
    reported_historical_paths = set(
        _read_preserved_path_record(
            conflict_root,
            HISTORICAL_EXTERNAL_REPORTED_RECORD,
            "历史保留已提示路径",
        )
    )
    pending_historical_paths = set(
        _read_preserved_path_record(
            conflict_root,
            HISTORICAL_EXTERNAL_PENDING_RECORD,
            "历史保留待提示路径",
        )
    )
    historical_paths.update(current_historical_paths)
    historical_roots = {
        prefix / BASE / PRESERVED_DIR,
        prefix / BACKUPS if WINDOWS else (prefix / BASE).parent,
    }
    for historical_root in historical_roots:
        if not exists(historical_root):
            continue
        with suppress(OSError, InstallError):
            safe_parent_chain(prefix, historical_root)
            for retained in historical_root.iterdir():
                if PRESERVED_UUID_NAME.fullmatch(retained.name) is None:
                    continue
                retained_info = retained.lstat()
                if (
                    not stat.S_ISDIR(retained_info.st_mode)
                    or stat.S_ISLNK(retained_info.st_mode)
                    or reparse_point(retained_info)
                ):
                    continue
                for record_name in (
                    EXTERNAL_PRESERVED_RECORD,
                    HISTORICAL_EXTERNAL_PRESERVED_RECORD,
                ):
                    historical_record = (
                        retained / ".preserved-concurrent-edit" / record_name
                    )
                    if historical_record == rec_path or not regular(historical_record):
                        continue
                    try:
                        historical_loaded = read_json(
                            historical_record,
                            "已处理冲突归档记录",
                        )
                    except (OSError, InstallError, UnicodeError):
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

    old_pending = prefix / BASE / TRANSACTION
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
        if not exists(cand) and old_pending != root:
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
    scan_roots = (root, prefix / BIN_PRESERVED_DIR, prefix / LAUNCHER.parent / BIN_PRESERVED_DIR)
    for scan_root in scan_roots:
        if not exists(scan_root) or not scan_root.is_dir():
            continue
        with suppress(OSError):
            for directory, _, _ in os.walk(scan_root, followlinks=False):
                dir_path = Path(directory)
                if PRESERVED_UUID_NAME.fullmatch(dir_path.name) is None:
                    continue
                for candidate in (dir_path / LAUNCHER, dir_path / LAUNCHER.name):
                    if candidate in seen:
                        continue
                    if candidate in historical_paths:
                        continue
                    if candidate.is_relative_to(root):
                        add_path(candidate)
                        continue
                    if root == old_pending and exists(conflict_root):
                        if (
                            historical_output is not None
                            and candidate not in historical_output
                            and exists(candidate)
                            and regular(candidate)
                        ):
                            historical_output.append(candidate)
                        continue
                    add_path(candidate, exclude_historical=True)
    return found


@dataclass(frozen=True)
class _Journal:
    old_files: Optional[dict[str, str]]
    new_files: Optional[dict[str, str]]
    staged_launcher: Optional[str] = None
    backup_launcher: Optional[str] = None
    backup_id: Optional[str] = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "schema": 1,
            "old": self.old_files,
            "new": self.new_files,
        }
        if self.staged_launcher is not None:
            data["staged_launcher"] = self.staged_launcher
        if self.backup_launcher is not None:
            data["backup_launcher"] = self.backup_launcher
        if self.backup_id is not None:
            data["backup_id"] = self.backup_id
        return data


@dataclass(frozen=True)
class _VerifiedFile:
    rel: str
    rel_path: Path
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    expected_kind: str
    expected_hash: Optional[str] = None
    expected_receipt: Optional[dict[str, str]] = None
    expected_journal: Optional[dict[str, object]] = None


@dataclass(frozen=True)
class _TreeInspection:
    unknown: list[str]
    files: list[_VerifiedFile]
    dirs: list[Path]


@dataclass(frozen=True)
class _CleanupResult:
    old_files: Optional[dict[str, str]] = None
    new_files: Optional[dict[str, str]] = None
    journal_valid: bool = False
    preserved: Optional[Path] = None
    empty_removed: bool = False


@dataclass(frozen=True)
class _StaleCleanupReport:
    staging_outcome: Optional[str] = None


def _validate_journal_bin_path(raw: object, pending: Path) -> str:
    if not isinstance(raw, str):
        raise InstallError("安装恢复记录格式不受支持：{}".format(pending))
    staged_path = Path(raw)
    if (
        staged_path.parent != LAUNCHER.parent
        or not STAGED_LAUNCHER_NAME.fullmatch(staged_path.name)
        or raw != (LAUNCHER.parent / staged_path.name).as_posix()
    ):
        raise InstallError("安装恢复记录中的启动器暂存路径无效：{}".format(raw))
    return raw


def _parse_journal(pending: Path) -> _Journal:
    journal_path = pending / JOURNAL
    if exists(journal_path):
        info = journal_path.lstat()
        if not stat.S_ISREG(info.st_mode) or reparse_point(info):
            raise InstallError("安装恢复记录不是普通文件：{}".format(journal_path))
    journal = read_json(journal_path, "安装恢复记录")
    allowed_keys = {"schema", "old", "new", "staged_launcher", "backup_launcher", "backup_id"}
    if (
        not isinstance(journal, dict)
        or not ({"schema", "old", "new"} <= set(journal) <= allowed_keys)
        or type(journal["schema"]) is not int
        or journal["schema"] != 1
    ):
        raise InstallError("安装恢复记录格式不受支持：{}".format(pending))
    old_files = None if journal["old"] is None else checked_hashes(journal["old"])
    new_files = None if journal["new"] is None else checked_hashes(journal["new"])
    if old_files is None and new_files is None:
        raise InstallError("安装恢复记录格式不受支持：{}".format(pending))
    staged_launcher: Optional[str] = None
    if "staged_launcher" in journal:
        staged_launcher = _validate_journal_bin_path(journal["staged_launcher"], pending)
    backup_launcher: Optional[str] = None
    if "backup_launcher" in journal:
        if old_files is None or new_files is None:
            raise InstallError("安装恢复记录格式不受支持：{}".format(pending))
        backup_launcher = _validate_journal_bin_path(journal["backup_launcher"], pending)
        if backup_launcher == staged_launcher:
            raise InstallError("安装恢复记录中的启动器暂存路径冲突：{}".format(backup_launcher))
    backup_id: Optional[str] = None
    if "backup_id" in journal:
        if old_files is None or new_files is None:
            raise InstallError("安装恢复记录格式不受支持：{}".format(pending))
        raw_backup_id = journal["backup_id"]
        if not isinstance(raw_backup_id, str) or HEX32_NAME.fullmatch(raw_backup_id) is None:
            raise InstallError("安装恢复记录中的备份编号无效：{}".format(pending))
        backup_id = raw_backup_id
    return _Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )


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
            return _load_json_bytes(data, "安装恢复记录") == expected_journal
        if expected_kind == "receipt":
            return _checked_receipt_object(_load_json_bytes(data, "安装清单")) == expected_receipt
        return expected_hash is not None and digest(data) == expected_hash
    except (InstallError, UnicodeError):
        return False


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
    rid = _release_id_for_files(files)
    if _has_flat_package(files):
        expected_dirs.add((prefix_rel / "app/daily_fortune").as_posix())
    if rid is not None:
        expected_dirs.add((prefix_rel / "app/releases").as_posix())
        expected_dirs.add((prefix_rel / "app/releases" / rid).as_posix())
        expected_dirs.add((prefix_rel / "app/releases" / rid / "daily_fortune").as_posix())
    launcher_key = LAUNCHER.as_posix()
    for relative, expected_hash in files.items():
        if relative == launcher_key:
            if include_launcher:
                expected_dirs.add((prefix_rel / LAUNCHER.parent).as_posix())
                expected_files[(prefix_rel / LAUNCHER).as_posix()] = expected_hash
        else:
            sub = Path(relative).relative_to(APP)
            expected_files[(prefix_rel / "app" / sub).as_posix()] = expected_hash
    receipt_rel = (prefix_rel / RECEIPT.name).as_posix()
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
) -> _TreeInspection:
    unknown: list[str] = []
    verified_files: list[_VerifiedFile] = []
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
            if stat.S_ISDIR(info.st_mode) and not reparse_point(info):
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
                or reparse_point(info)
            ):
                unknown.append(rel)
                continue
            try:
                if rel == JOURNAL:
                    if read_json(entry, "安装恢复记录") != expected_journal:
                        unknown.append(rel)
                    else:
                        verified_files.append(
                            _VerifiedFile(
                                rel=rel,
                                rel_path=rel_path,
                                dev=info.st_dev,
                                ino=info.st_ino,
                                size=info.st_size,
                                mtime_ns=info.st_mtime_ns,
                                ctime_ns=info.st_ctime_ns,
                                expected_kind="journal",
                                expected_journal=expected_journal,
                            )
                        )
                elif rel in expected_receipts:
                    expected_receipt = expected_receipts[rel]
                    if read_receipt(entry) != expected_receipt:
                        unknown.append(rel)
                    else:
                        verified_files.append(
                            _VerifiedFile(
                                rel=rel,
                                rel_path=rel_path,
                                dev=info.st_dev,
                                ino=info.st_ino,
                                size=info.st_size,
                                mtime_ns=info.st_mtime_ns,
                                ctime_ns=info.st_ctime_ns,
                                expected_kind="receipt",
                                expected_receipt=expected_receipt,
                            )
                        )
                else:
                    expected_hash = expected_files[rel]
                    with entry.open("rb") as stream:
                        _, actual_hash = _stream_sha256(stream)
                    if expected_hash is None or actual_hash != expected_hash:
                        unknown.append(rel)
                    else:
                        verified_files.append(
                            _VerifiedFile(
                                rel=rel,
                                rel_path=rel_path,
                                dev=info.st_dev,
                                ino=info.st_ino,
                                size=info.st_size,
                                mtime_ns=info.st_mtime_ns,
                                ctime_ns=info.st_ctime_ns,
                                expected_kind="file",
                                expected_hash=expected_hash,
                            )
                        )
            except (OSError, InstallError, UnicodeError):
                unknown.append(rel)

    scan(root)
    return _TreeInspection(unknown=unknown, files=verified_files, dirs=verified_dirs)


def _allow_preserved_source_record(
    prefix: Optional[Path],
    directory: Path,
    expected_files: dict[str, Optional[str]],
) -> None:
    if prefix is None:
        return
    rec_path = directory / PRESERVED_SOURCE_RECORD
    if not exists(rec_path):
        return
    if _parse_preserved_source_record(prefix, rec_path) is not None:
        expected_files[PRESERVED_SOURCE_RECORD] = digest(rec_path.read_bytes())


def _verified_cleanup_subset(
    directory: Path,
    journal: _Journal,
    *,
    root_label: str,
    prefix: Optional[Path] = None,
) -> _TreeInspection:
    expected_dirs: set[str] = set()
    expected_files: dict[str, Optional[str]] = {JOURNAL: None}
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
                _copy_fd_posix_xattrs(stream.fileno(), out_fd, target, tmp)
                if sys.platform == "darwin":
                    _copy_fd_darwin_acl(stream.fileno(), out_fd, target, tmp)
                os.fchmod(out_fd, final_mode)
                if stat.S_IMODE(os.fstat(out_fd).st_mode) != final_mode:
                    raise InstallError("无法恢复目标文件权限：{}".format(tmp))
            os.fsync(out_stream.fileno())
        try:
            rename_exclusive(tmp, target)
            published = target
        except FileExistsError:
            dest = target.with_name(f"{target.name}.recovered-{uuid.uuid4().hex}")
            rename_exclusive(tmp, dest)
            published = dest
        _fsync_dir_required(published.parent)
        return published
    except BaseException as error:
        if published is None and exists(tmp) and isinstance(
            error,
            (OSError, InstallError, UnicodeError),
        ):
            raise InstallError(
                "恢复数据写入或同步失败，临时副本已保留至 {}：{}".format(tmp, error)
            ) from error
        raise


def _unlink_verified_file_unprotected(
    root: Path,
    item: _VerifiedFile,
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
        or reparse_point(pre_info)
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
                or reparse_point(fd_pre)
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
                        if exists(quarantine_dir) and not any(quarantine_dir.iterdir()):
                            quarantine_dir.rmdir()
                            _fsync_dir_required(path.parent)

                try:
                    rename_exclusive(path, quarantine)
                except FileNotFoundError:
                    remove_empty_quarantine_dir()
                    return None
                except OSError as error:
                    remove_empty_quarantine_dir()
                    return f"{item.rel}（{error}）"
                try:
                    _fsync_dir_required(path.parent)
                    _fsync_dir_required(quarantine_dir)
                    _fsync_dir_required(quarantine_dir.parent)
                except (OSError, InstallError) as sync_error:
                    if exists(quarantine) and not exists(path):
                        try:
                            rename_exclusive(quarantine, path)
                            with suppress(OSError, InstallError):
                                _fsync_dir_required(path.parent)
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
                    or reparse_point(quarantined_info)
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
                    if not exists(path):
                        try:
                            rename_exclusive(quarantine, path)
                            _fsync_dir_required(path.parent)
                            remove_empty_quarantine_dir()
                        except OSError as error:
                            return f"{item.rel}（{quarantine}，{error}）"
                    return item.rel
                if exists(path):
                    return item.rel
                try:
                    quarantine.unlink()
                except FileNotFoundError:
                    return item.rel
                except OSError as error:
                    if not exists(path):
                        try:
                            rename_exclusive(quarantine, path)
                            _fsync_dir_required(path.parent)
                            remove_empty_quarantine_dir()
                        except OSError:
                            pass
                    return f"{item.rel}（{error}）"
                try:
                    _fsync_dir_required(path.parent)
                    _fsync_dir_required(quarantine_dir)
                except (OSError, InstallError) as sync_error:
                    fd_after = os.fstat(stream.fileno())
                    stream.seek(0)
                    try:
                        recovered = _restore_unlinked_stream(
                            stream,
                            path,
                            fd_after,
                        )
                    except (OSError, InstallError, UnicodeError) as recovery_error:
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
                    except (OSError, InstallError, UnicodeError) as error:
                        return f"{item.rel}（{error}）"
                    return item.rel
                return None
    except (OSError, InstallError, UnicodeError) as error:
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
    item: _VerifiedFile,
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
            item.rel_path == LAUNCHER
            or path == prefix / LAUNCHER
            or (
                path.parent == prefix / LAUNCHER.parent
                and STAGED_LAUNCHER_NAME.fullmatch(path.name) is not None
            )
        )
        and item.expected_kind == "file"
    )
    if guardable and exists(path):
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
            old_item = _VerifiedFile(
                rel=old_guard.relative_to(root).as_posix(),
                rel_path=old_guard.relative_to(root),
                dev=guard_info.st_dev,
                ino=guard_info.st_ino,
                size=guard_info.st_size,
                mtime_ns=guard_info.st_mtime_ns,
                ctime_ns=guard_info.st_ctime_ns,
                expected_kind="file",
                expected_hash=digest(raw),
            )
            with suppress(OSError, InstallError):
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
            if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
                return item.rel
            guard = path.with_name(f".daily-fortune-unlink-guard-{uuid.uuid4().hex}-{path.name}")
            try:
                os.link(path, guard)
                _fsync_dir_required(guard.parent)
            except OSError as error:
                return f"{item.rel}（无法建立同卷保护名：{error}）"
            protected_info = path.lstat()
            active_item = _VerifiedFile(
                rel=item.rel,
                rel_path=item.rel_path,
                dev=protected_info.st_dev,
                ino=protected_info.st_ino,
                size=protected_info.st_size,
                mtime_ns=protected_info.st_mtime_ns,
                ctime_ns=protected_info.st_ctime_ns,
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
    if issue is not None and guard is not None and exists(path) and exists(guard):
        path_info = path.lstat()
        guard_info = guard.lstat()
        if (
            path_info.st_dev == guard_info.st_dev
            and path_info.st_ino == guard_info.st_ino
        ):
            raw = guard.read_bytes()
            restored_guard_item = _VerifiedFile(
                rel=guard.relative_to(root).as_posix(),
                rel_path=guard.relative_to(root),
                dev=guard_info.st_dev,
                ino=guard_info.st_ino,
                size=guard_info.st_size,
                mtime_ns=guard_info.st_mtime_ns,
                ctime_ns=guard_info.st_ctime_ns,
                expected_kind="file",
                expected_hash=digest(raw),
            )
            with suppress(OSError, InstallError):
                _unlink_verified_file_unprotected(
                    root,
                    restored_guard_item,
                )
    if issue is None and guard is not None and exists(guard):
        guard_info = guard.lstat()
        expected_hash = active_item.expected_hash
        if expected_hash is None:
            return f"{item.rel}（缺少启动器保护校验值）"
        if guard_info.st_nlink == 1:
            if prefix is None:
                return f"{item.rel}（缺少启动器保护根目录）"
            try:
                preserved_guard = _preserve_launcher_last_name(prefix, guard)
            except (OSError, InstallError) as error:
                return f"{item.rel}（无法持久保留最后一个启动器保护名：{error}）"
            guard_info = guard.lstat()
        cleanup_guard_item = _VerifiedFile(
            rel=guard.relative_to(root).as_posix(),
            rel_path=guard.relative_to(root),
            dev=guard_info.st_dev,
            ino=guard_info.st_ino,
            size=guard_info.st_size,
            mtime_ns=guard_info.st_mtime_ns,
            ctime_ns=guard_info.st_ctime_ns,
            expected_kind="file",
            expected_hash=expected_hash,
        )
        guard_issue = _unlink_verified_file_unprotected(root, cleanup_guard_item)
        if guard_issue is not None:
            return guard_issue
        _fsync_dir_required(guard.parent)
        if preserved_guard is not None:
            assert prefix is not None
            _clear_unlink_preserved_notice(prefix, preserved_guard)
    return issue


@dataclass(frozen=True)
class _BinCleanupOutcome:
    status: str  # "cleaned" | "unlink_failed" | "unverified"
    rel_path: str
    issue: Optional[str] = None
    matched_hash: Optional[str] = None


def _parse_bin_cleanup_record(path: Path) -> Optional[tuple[str, list[str]]]:
    if not BIN_CLEANUP_NAME.fullmatch(path.name) or not regular(path):
        return None
    try:
        data = read_json(path, "暂存启动器清理记录")
    except (OSError, InstallError, UnicodeError):
        return None
    if not isinstance(data, dict) or set(data.keys()) != {"schema", "path", "hashes"}:
        return None
    if data.get("schema") != 1:
        return None
    rel_path = data.get("path")
    hashes = data.get("hashes")
    if not isinstance(rel_path, str):
        return None
    rel_obj = Path(rel_path)
    if rel_obj.parent != LAUNCHER.parent or STAGED_LAUNCHER_NAME.fullmatch(rel_obj.name) is None:
        return None
    if not isinstance(hashes, list) or not hashes:
        return None
    if not all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item) for item in hashes):
        return None
    return rel_path, list(hashes)


def _write_bin_cleanup_record(prefix: Path, rel_path: str, matched_hash: str) -> Path:
    base = prefix / BASE
    safe_parent_chain(prefix, base)
    record_path = base / f"{BIN_CLEANUP_PREFIX}{uuid.uuid4().hex}"
    payload = {"schema": 1, "path": rel_path, "hashes": [matched_hash]}
    write_new(record_path, _encode_marker(payload), 0o600, sync=True)
    return record_path


def _cleanup_registered_bin_file_detailed(
    prefix: Path,
    rel_path: str,
    candidate_hashes: list[str],
    *,
    keep_last_name: bool = True,
) -> _BinCleanupOutcome:
    target = prefix / rel_path
    if sys.platform != "win32":
        quarantine_issue = _recover_quarantined_bin_target(prefix, target)
        if quarantine_issue is not None:
            return _BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=quarantine_issue)
    if not exists(target):
        guard_issue = _cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=keep_last_name,
        )
        if guard_issue is not None:
            return _BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=guard_issue)
        return _BinCleanupOutcome(status="cleaned", rel_path=rel_path)
    try:
        safe_parent_chain(prefix, target.parent)
        info = target.lstat()
    except (OSError, InstallError) as error:
        print("暂存启动器校验失败，已保留原文件：{}（{}）".format(target, error), file=sys.stderr)
        return _BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
        print("暂存启动器不是普通文件或为符号链接，已保留原文件：{}".format(target), file=sys.stderr)
        return _BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    try:
        actual_hash = digest(target.read_bytes())
    except OSError as error:
        print("暂存启动器读取失败，已保留原文件：{}（{}）".format(target, error), file=sys.stderr)
        return _BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    if actual_hash not in candidate_hashes:
        _cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=keep_last_name,
        )
        print("暂存启动器含未验证内容或无法删除，已保留原文件：{}".format(target), file=sys.stderr)
        return _BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=rel_path)
    if not keep_last_name:
        try:
            _remove_owned_file(target)
        except (OSError, InstallError) as error:
            if exists(target):
                return _BinCleanupOutcome(
                    status="unlink_failed", rel_path=rel_path, issue=str(error), matched_hash=actual_hash,
                )
        guard_issue = _cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=False,
        )
        if guard_issue is not None:
            return _BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=guard_issue)
        return _BinCleanupOutcome(status="cleaned", rel_path=rel_path)
    item = _VerifiedFile(
        rel=rel_path,
        rel_path=Path(rel_path),
        dev=info.st_dev,
        ino=info.st_ino,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
        expected_kind="file",
        expected_hash=actual_hash,
    )
    issue = _unlink_verified_file(
        prefix,
        item,
        verify_identity=True,
        prefix=prefix,
    )
    if issue is None:
        guard_issue = _cleanup_target_bin_guards(
            prefix,
            target,
            candidate_hashes,
            keep_last_name=True,
        )
        if guard_issue is not None:
            return _BinCleanupOutcome(status="unlink_failed", rel_path=rel_path, issue=guard_issue)
        return _BinCleanupOutcome(status="cleaned", rel_path=rel_path)
    if issue == rel_path:
        print("暂存启动器含未验证内容或无法删除，已保留原文件：{}".format(target), file=sys.stderr)
        return _BinCleanupOutcome(status="unverified", rel_path=rel_path, issue=issue)
    return _BinCleanupOutcome(
        status="unlink_failed",
        rel_path=rel_path,
        issue=issue,
        matched_hash=actual_hash,
    )


def _cleanup_staged_launcher(
    prefix: Path,
    journal: _Journal,
    *,
    record_retry: bool = False,
    archive_old_on_commit: bool = False,
) -> Optional[str]:
    launcher_key = LAUNCHER.as_posix()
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
            quarantine_issue = _recover_quarantined_bin_target(prefix, target)
            if quarantine_issue is not None:
                issues.append(quarantine_issue)
                continue
        if (
            archive_old_on_commit
            and old_launcher_hash is not None
            and old_launcher_hash != new_launcher_hash
            and exists(target)
        ):
            try:
                safe_parent_chain(prefix, target.parent)
                info = target.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and not stat.S_ISLNK(info.st_mode)
                    and not reparse_point(info)
                    and digest(target.read_bytes()) == old_launcher_hash
                    and _find_launcher_archive(prefix, journal.backup_id) is None
                ):
                    archived_old = _archive_launcher_on_volume(prefix, target, backup_id=journal.backup_id)
                    if not _matches_file_digest(archived_old, old_launcher_hash):
                        issues.append(str(archived_old))
                    guard_issue = _cleanup_target_bin_guards(
                        prefix, target, candidate_hashes, keep_last_name=True,
                    )
                    if guard_issue is not None:
                        issues.append(guard_issue)
                    continue
            except (OSError, InstallError) as error:
                print("暂存启动器校验失败，已保留原文件：{}（{}）".format(target, error), file=sys.stderr)
                issues.append(rel_path)
                continue
        if not candidate_hashes:
            if exists(target):
                print("暂存启动器含未验证内容或无法删除，已保留原文件：{}".format(target), file=sys.stderr)
                issues.append(rel_path)
            continue
        outcome = _cleanup_registered_bin_file_detailed(
            prefix, rel_path, candidate_hashes, keep_last_name=updating,
        )
        if outcome.status == "unlink_failed":
            if record_retry and outcome.matched_hash is not None:
                record = _write_bin_cleanup_record(prefix, rel_path, outcome.matched_hash)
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

    archive_path = _find_launcher_archive(prefix, journal.backup_id)
    if archive_old_on_commit:
        if archive_path is not None and (
            old_launcher_hash is None or not _matches_file_digest(archive_path, old_launcher_hash)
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
            and _matches_file_digest(archive_path, new_launcher_hash)
        ):
            archive_root = archive_path.parent
            if archive_path.is_relative_to(prefix / BIN_BACKUPS_DIR):
                safe_root = prefix / BIN_BACKUPS_DIR
            else:
                safe_root = prefix / LAUNCHER.parent / BIN_BACKUPS_DIR
            with suppress(OSError, InstallError):
                safe_parent_chain(prefix, archive_root)
            try:
                _unlink_verified_replaced_source(
                    archive_path,
                    new_launcher_hash,
                    safe_root,
                    prefix=prefix,
                )
            except (OSError, InstallError) as error:
                print("原启动器归档暂存含未验证内容或无法清理：{}（{}）".format(archive_path, error), file=sys.stderr)
                issues.append(str(archive_path))
        _cleanup_empty_launcher_archive_dirs(prefix, journal.backup_id)
    return "、".join(issues) if issues else None


def _delete_verified_tree(
    directory: Path,
    inspection: _TreeInspection,
    *,
    prefix: Optional[Path] = None,
) -> list[str]:
    leftovers: list[str] = []
    journal_item: Optional[_VerifiedFile] = None
    for item in inspection.files:
        if item.rel == JOURNAL:
            journal_item = item
            continue
        failure = _unlink_verified_file(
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
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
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
    unexpected_root = [name for name in remaining if name != JOURNAL]
    if unexpected_root:
        return unexpected_root
    if journal_item is not None:
        failure = _unlink_verified_file(directory, journal_item, verify_identity=True)
        if failure is not None:
            return [failure]
    elif JOURNAL in remaining:
        return [JOURNAL]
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
        _move_to_preserved(prefix, directory, before_move=before_move)
        if before_move is not None
        else _move_to_preserved(prefix, directory)
    )
    print("{}，已保留至：{}".format(message_prefix, destination), file=sys.stderr)
    return destination


def _committed_action_for_cleanup(
    journal: Optional[_Journal],
    tag: Optional[str],
) -> Optional[_CommittedAction]:
    if journal is None:
        if tag == "installed":
            return _CommittedAction(action="installed")
        if tag == "uninstalled":
            return _CommittedAction(action="uninstalled")
        return None
    if tag in {None, "installed"} and journal.old_files is None and journal.new_files is not None:
        return _CommittedAction(action="installed", files=journal.new_files)
    if tag in {None, "uninstalled"} and journal.old_files is not None and journal.new_files is None:
        return _CommittedAction(action="uninstalled")
    return None


def _cleanup_verified_directory(
    prefix: Path,
    directory: Path,
    *,
    label: str,
    allow_empty_rmdir: bool = False,
    promote_commit: bool = False,
    cleanup_tag: Optional[str] = None,
) -> _CleanupResult:
    try:
        entries = list(directory.iterdir())
    except OSError as error:
        dest = _preserve_unverified_directory(prefix, directory, "{}不可读取（{}）".format(label, error))
        return _CleanupResult(preserved=dest)
    if not entries:
        if allow_empty_rmdir:
            if promote_commit:
                committed = _committed_action_for_cleanup(None, cleanup_tag)
                if committed is not None:
                    _write_committed_marker(prefix, committed, replace_existing=False)
            try:
                directory.rmdir()
                return _CleanupResult(empty_removed=True)
            except OSError as error:
                dest = _preserve_unverified_directory(
                    prefix,
                    directory,
                    "{}为空且清理失败（{}）".format(label, error),
                )
                return _CleanupResult(preserved=dest)
        dest = _preserve_unverified_directory(prefix, directory, "{}为空且缺少有效恢复记录".format(label))
        return _CleanupResult(preserved=dest)
    try:
        journal = _parse_journal(directory)
    except (OSError, InstallError, UnicodeError) as error:
        dest = _preserve_unverified_directory(prefix, directory, "{}缺少有效恢复记录（{}）".format(label, error))
        return _CleanupResult(preserved=dest)
    stale_preserved_source: Optional[tuple[Path, str, Path]] = None
    if exists(directory / PRESERVED_SOURCE_RECORD):
        parsed_rec = _parse_preserved_source_record(prefix, directory / PRESERVED_SOURCE_RECORD)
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
        return _CleanupResult(
            old_files=journal.old_files,
            new_files=journal.new_files,
            journal_valid=True,
            preserved=dest,
        )
    if promote_commit:
        committed = _committed_action_for_cleanup(journal, cleanup_tag)
        if committed is not None:
            _write_committed_marker(prefix, committed, replace_existing=False)
    leftovers = _delete_verified_tree(directory, inspection, prefix=prefix)
    if leftovers or exists(directory):
        detail = "、".join(leftovers) if leftovers else directory.name
        dest = _preserve_unverified_directory(
            prefix,
            directory,
            "{}部分内容未能删除（{}）".format(label, detail),
        )
        return _CleanupResult(
            old_files=journal.old_files,
            new_files=journal.new_files,
            journal_valid=True,
            preserved=dest,
        )
    _report_preserved_source_cleanup(stale_preserved_source)
    return _CleanupResult(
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
    if not exists(arch_file):
        return
    try:
        safe_parent_chain(matched_root, arch_file.parent)
    except (OSError, InstallError):
        return
    if _matches_file_digest(arch_file, exp_hash):
        print("跨卷恢复已保留原启动器对象至：{}".format(arch_file))
    elif regular(arch_file):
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
        raise InstallError("安装变更缺少有效的版本清单。")
    base = prefix / BASE
    safe_parent_chain(prefix, base)
    draft = base / STAGING
    if exists(draft):
        raise InstallError("检测到未清理的暂存目录：{}".format(draft))
    init_kind = "install" if old_files is None else "change"
    init_dir = base / f"{INIT_PREFIX}{init_kind}-{uuid.uuid4().hex}"
    init_dir.mkdir(mode=0o700)
    journal_obj = _Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )
    try:
        write_new(
            init_dir / JOURNAL,
            json.dumps(journal_obj.to_dict(), ensure_ascii=False).encode("utf-8"),
            0o600,
            sync=True,
        )
        _rename_no_replace(init_dir, draft)
    except BaseException:
        if exists(init_dir):
            with suppress(OSError, InstallError):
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
        if exists(draft):
            with suppress(OSError, InstallError):
                _cleanup_verified_directory(prefix, draft, label="暂存目录")


def _cleanup_stale_staging(prefix: Path) -> _StaleCleanupReport:
    base = prefix / BASE
    if not exists(base):
        return _StaleCleanupReport()
    safe_parent_chain(prefix, base)
    reverted_install = False
    cleaned_staging = False
    staging = base / STAGING
    if exists(staging):
        info = staging.lstat()
        if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
            raise InstallError("暂存目录不是普通目录或为符号链接，已停止：{}".format(staging))
        result = _cleanup_verified_directory(prefix, staging, label="暂存目录", allow_empty_rmdir=False)
        if result.journal_valid:
            if result.old_files is None:
                reverted_install = True
            else:
                cleaned_staging = True
    for entry in sorted(base.iterdir()):
        if entry.name.startswith(MARKER_TMP_PREFIX):
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or reparse_point(info):
                raise InstallError("临时标记文件不是普通文件或为符号链接，已停止：{}".format(entry))
            if MARKER_TMP_NAME.fullmatch(entry.name) is None:
                _preserve_unverified_directory(prefix, entry, "临时标记文件名称非程序生成")
                continue
            try:
                fd_info, raw = _read_marker_temp_bytes(entry)
                if not _is_disposable_marker_temp(prefix, raw):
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
        elif entry.name.startswith(INIT_PREFIX):
            info = entry.lstat()
            if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
                raise InstallError("暂存初始化目录不是普通目录或为符号链接，已停止：{}".format(entry))
            is_install_init = bool(INIT_INSTALL_NAME.fullmatch(entry.name))
            is_change_init = bool(INIT_CHANGE_NAME.fullmatch(entry.name))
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
        elif entry.name.startswith(BIN_CLEANUP_PREFIX):
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or reparse_point(info):
                raise InstallError("暂存启动器清理记录不是普通文件或为符号链接，已停止：{}".format(entry))
            parsed_bin = _parse_bin_cleanup_record(entry)
            if parsed_bin is None:
                _preserve_unverified_directory(prefix, entry, "暂存启动器清理记录异常")
                continue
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
                _remove_owned_file(entry)
            except (OSError, InstallError) as error:
                _preserve_unverified_directory(prefix, entry, "暂存启动器清理记录删除失败（{}）".format(error))
        elif entry.name.startswith(CLEANUP_PREFIX):
            info = entry.lstat()
            if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
                raise InstallError("清理目录不是普通目录或为符号链接，已停止：{}".format(entry))
            match = CLEANUP_UUID_NAME.fullmatch(entry.name)
            if match is None:
                _preserve_unverified_directory(prefix, entry, "清理目录名称非程序生成")
                continue
            tag = match.group("phase")
            _cleanup_verified_directory(
                prefix,
                entry,
                label="遗留清理目录",
                allow_empty_rmdir=True,
                promote_commit=True,
                cleanup_tag=tag,
            )
    staging_outcome: Optional[str] = None
    if reverted_install:
        staging_outcome = "reverted_install"
    elif cleaned_staging:
        staging_outcome = "cleaned_staging"
    return _StaleCleanupReport(staging_outcome=staging_outcome)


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
        safe_parent_chain(trusted_root, directory)
        if not exists(directory):
            raise InstallError("程序目录缺失：{}".format(directory))
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
            raise InstallError("程序目录不是普通目录或为符号链接，已停止：{}".format(directory))
    for relative, value in expected_files.items():
        path = root / relative
        if allow_modified_out is None:
            check_file(path, value)
        elif not regular(path):
            raise InstallError("文件已改动、缺失或为符号链接：{}".format(path))
        elif digest(path.read_bytes()) != value:
            allow_modified_out.add(path)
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
            raise InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(entry.parent))
        check_removable(entry.parent)
        rel = entry.relative_to(root)
        target = quarantine_base / rel
        safe_parent_chain(quarantine_root.parent, quarantine_root)
        quarantine_root.mkdir(mode=0o700, exist_ok=True)
        if quarantine_subpath != Path():
            safe_parent_chain(quarantine_root, quarantine_base)
            quarantine_base.mkdir(parents=True, mode=0o700, exist_ok=True)
        if rel.parent != Path():
            safe_parent_chain(quarantine_base, target.parent)
            target.parent.mkdir(parents=True, exist_ok=True)
        if exists(target):
            target = target.with_name(f"{target.name}-{uuid.uuid4().hex}")
        rename_exclusive(entry, target)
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
    if not exists(directory):
        return False
    safe_parent_chain(trusted_root, directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
        raise InstallError("程序目录不是普通目录或为符号链接，已停止：{}".format(directory))
    extras = [entry for entry in sorted(directory.iterdir()) if entry.name not in allowed_names]
    if not extras:
        return False
    if not os.access(directory, os.R_OK | os.W_OK | os.X_OK):
        raise InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(directory))
    check_removable(directory)
    quarantine_base = quarantine_root / quarantine_subpath
    for entry in extras:
        safe_parent_chain(quarantine_root.parent, quarantine_root)
        quarantine_root.mkdir(mode=0o700, exist_ok=True)
        if quarantine_subpath != Path():
            safe_parent_chain(quarantine_root, quarantine_base)
            quarantine_base.mkdir(parents=True, mode=0o700, exist_ok=True)
        target = quarantine_base / entry.name
        if exists(target):
            target = target.with_name(f"{target.name}-{uuid.uuid4().hex}")
        rename_exclusive(entry, target)
    return True


def _quarantine_extra_app_entries(
    app: Path,
    files: dict[str, str],
    quarantine_root: Path,
    *,
    trusted_root: Path,
) -> bool:
    rid = _release_id_for_files(files)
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
        if _has_flat_package(files):
            flat = app / "daily_fortune"
            required_dirs += (flat,)
            allowed_child_dirs[app].add(flat.name)
            allowed_child_dirs[flat] = set()
    expected = {
        Path(relative).relative_to(APP).as_posix(): value
        for relative, value in files.items()
        if relative != LAUNCHER.as_posix()
    }
    quarantined = _quarantine_extra_entries_in_dirs(
        app,
        required_dirs,
        allowed_child_dirs,
        expected,
        quarantine_root,
        trusted_root=trusted_root,
    )
    check_application(app, files)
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
    code_prefix = APP / code_rel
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
    safe_parent_chain(trusted_root, required_dirs[-1])
    actual: set[str] = set()
    for current, directories, names in os.walk(code_dir, followlinks=False):
        for name in directories:
            path = Path(current) / name
            if path not in allowed_subdirs:
                raise InstallError("程序目录含未知目录或符号链接：{}".format(path))
        actual.update((Path(current) / name).relative_to(code_dir).as_posix() for name in names)
    if actual != expected.keys():
        raise InstallError("程序文件缺失或含未知文件，请检查 {}。".format(code_dir))
    for relative, value in expected.items():
        path = code_dir / relative
        if allow_modified_out is None:
            check_file(path, value)
        elif not regular(path):
            raise InstallError("文件已改动、缺失或为符号链接：{}".format(path))
        elif digest(path.read_bytes()) != value:
            allow_modified_out.add(path)
    return quarantined


def change_paths(prefix, old_files, new_files):
    slots = [(prefix / APP, Path(APP.name))]
    launcher = LAUNCHER.as_posix()
    if old_files is None or new_files is None or old_files[launcher] != new_files[launcher]:
        slots.append((prefix / LAUNCHER, LAUNCHER))
    slots.append((prefix / RECEIPT, Path(RECEIPT.name)))
    return slots


def check_slot(path, slot, files):
    if slot == Path(APP.name):
        check_application(path, files)
    elif slot == Path(RECEIPT.name):
        if read_receipt(path) != files:
            raise InstallError("安装清单在操作期间发生变化：{}".format(path))
    else:
        check_file(path, files[LAUNCHER.as_posix()])


def _transaction_unknown_entries(
    pending: Path,
    journal: _Journal,
    *,
    phase: str,
    prefix: Optional[Path] = None,
) -> _TreeInspection:
    expected_dirs: set[str] = set()
    expected_files: dict[str, Optional[str]] = {JOURNAL: None}
    expected_receipts: dict[str, dict[str, str]] = {}
    old_files = journal.old_files
    new_files = journal.new_files
    launcher_key = LAUNCHER.as_posix()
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
        rid = _release_id_for_files(new_files)
        if rid is not None:
            expected_dirs.add((Path("new") / "app/releases").as_posix())
            expected_dirs.add((Path("new") / "app/releases" / rid).as_posix())
            expected_dirs.add((Path("new") / "app/releases" / rid / "daily_fortune").as_posix())
        else:
            expected_dirs.add((Path("new") / "app/daily_fortune").as_posix())
        expected_dirs.add((Path("new") / LAUNCHER.parent).as_posix())
    else:
        raise AssertionError(f"unknown retire phase: {phase}")

    return _inspect_tree_entries(
        pending,
        expected_dirs=expected_dirs,
        expected_files=expected_files,
        expected_receipts=expected_receipts,
        expected_journal=journal.to_dict(),
        root_label=TRANSACTION,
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
    journal_obj = _Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )
    delivery_tx_id = (
        conflict_delivery_id
        if conflict_delivery_id is not None
        else _read_conflict_transaction_id(pending)
    )

    def bind_delivery(target: Path) -> None:
        if delivery_tx_id is not None:
            _bind_conflict_delivery_destination(prefix, target, delivery_tx_id)

    launcher_issue: Optional[str] = None
    if not keep_backup and phase in {"installed", "recovered"}:
        launcher_issue = _cleanup_staged_launcher(prefix, journal_obj, record_retry=True)
    inspection: Optional[_TreeInspection] = None
    unknown: list[str] = list(extra_unknown)
    if launcher_issue is not None:
        unknown.append(launcher_issue)
    if not keep_backup:
        if phase is None:
            unknown.append(TRANSACTION)
        else:
            inspection = _transaction_unknown_entries(pending, journal_obj, phase=phase, prefix=prefix)
            unknown.extend(inspection.unknown)
    if not keep_backup and phase in {"installed", "uninstalled"}:
        committed = _CommittedAction(
            action=phase,
            files=new_files if phase == "installed" else None,
        )
        _write_committed_marker(prefix, committed, replace_existing=True)
    if keep_backup:
        if (
            old_files is not None
            and new_files is not None
            and old_files[LAUNCHER.as_posix()] != new_files[LAUNCHER.as_posix()]
        ):
            saved_launcher = pending / LAUNCHER
            if not _matches_expected_slot_file(saved_launcher, "launcher", old_files):
                raise InstallError("备份目录缺少原启动器副本，已停止清理暂存启动器：{}".format(saved_launcher))
        launcher_issue = _cleanup_staged_launcher(
            prefix,
            journal_obj,
            record_retry=True,
            archive_old_on_commit=True,
        )
        if launcher_issue is not None:
            raise _ConcurrentModificationError(
                "暂存启动器或原启动器归档在更新提交前被外部修改，已中止更新并保留修改：{}".format(launcher_issue)
            )
        backup_name = f"{BACKUP_PREFIX}{backup_id}" if backup_id is not None else (BACKUP_PREFIX + uuid.uuid4().hex)
        destination = backup_directory(prefix) / backup_name
        bind_delivery(destination)
        rename_exclusive(pending, destination)
    elif unknown:
        destination = (
            _move_to_preserved(prefix, pending, before_move=bind_delivery)
            if delivery_tx_id is not None
            else _move_to_preserved(prefix, pending)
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
        destination = (prefix / BASE) / f"{CLEANUP_PREFIX}{phase_tag}{uuid.uuid4().hex}"
        # Moving the whole directory is the commit point. Cleanup can be interrupted
        # without leaving a half-written recovery record in the installation.
        bind_delivery(destination)
        rename_exclusive(pending, destination)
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
        if leftovers or exists(destination):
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
            except (OSError, InstallError) as error:
                print("安装变更已完成，暂存目录清理失败：{}（{}）".format(destination, error), file=sys.stderr)
    if not keep_backup and phase == "installed":
        _remove_pending_install_marker(prefix)
    return destination


def _validate_slot(
    path: Path,
    slot: Path,
    files: dict[str, str],
    quarantine_root: Path,
    *,
    trusted_root: Path,
) -> None:
    safe_parent_chain(trusted_root, path.parent if slot != Path(APP.name) else path)
    if slot == Path(APP.name):
        _quarantine_extra_app_entries(path, files, quarantine_root, trusted_root=trusted_root)
    else:
        check_slot(path, slot, files)


def _writable_evacuation_root(pending: Path, slots: list[Path]) -> Path:
    new_root = pending / "new"
    if not exists(new_root):
        new_root.mkdir(mode=0o700)
        return new_root
    info = new_root.lstat()
    if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
        raise InstallError("暂存目录不是普通目录或为符号链接，已停止：{}".format(new_root))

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
                    if not exists(parent):
                        parent = parent.parent
                        continue
                    parent_info = parent.lstat()
                except PermissionError:
                    return False
                if not stat.S_ISDIR(parent_info.st_mode) or reparse_point(parent_info):
                    raise InstallError("暂存目录不是普通目录或为符号链接，已停止：{}".format(parent))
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


def _matches_file_digest(path: Path, expected_hash: str) -> bool:
    try:
        return regular(path) and digest(path.read_bytes()) == expected_hash
    except OSError:
        return False


def _slot_matches_expected(path: Path, slot: Path, files: dict[str, str]) -> bool:
    try:
        if slot == Path(APP.name):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
                return False
            rid = _release_id_for_files(files)
            if rid is not None and _has_flat_package(files):
                safe_parent_chain(path.parent, path / "daily_fortune")
            package = (
                path / "daily_fortune"
                if rid is None
                else path / "releases" / rid / "daily_fortune"
            )
            safe_parent_chain(path.parent, package)
            pkg_info = package.lstat()
            if not stat.S_ISDIR(pkg_info.st_mode) or reparse_point(pkg_info):
                return False
            expected = {
                Path(relative).relative_to(APP).as_posix(): value
                for relative, value in files.items()
                if relative != LAUNCHER.as_posix()
            }
            for relative, expected_hash in expected.items():
                check_file(path / relative, expected_hash)
            return True
        if slot == Path(RECEIPT.name):
            return read_receipt(path) == files
        check_file(path, files[LAUNCHER.as_posix()])
        return True
    except (OSError, InstallError, UnicodeError):
        return False


def _slot_version(
    path: Path,
    slot: Path,
    old_files: dict[str, str],
    new_files: dict[str, str],
) -> Optional[str]:
    if slot == Path(APP.name):
        matches_old = _slot_matches_expected(path, slot, old_files)
        matches_new = _slot_matches_expected(path, slot, new_files)
        if not matches_old and not matches_new:
            return None
        old_map = {
            Path(relative).relative_to(APP).as_posix(): value
            for relative, value in old_files.items()
            if relative != LAUNCHER.as_posix()
        }
        new_map = {
            Path(relative).relative_to(APP).as_posix(): value
            for relative, value in new_files.items()
            if relative != LAUNCHER.as_posix()
        }
        if matches_old and matches_new:
            if old_map == new_map:
                return "same"
            old_only = {key for key in old_map if key not in new_map}
            new_only = {key for key in new_map if key not in old_map}
            old_has_disjoint = any(exists(path / rel) for rel in old_only)
            new_has_disjoint = any(exists(path / rel) for rel in new_only)
            if old_map.keys() < new_map.keys() and not old_has_disjoint:
                return "new"
            if new_map.keys() < old_map.keys() and not new_has_disjoint:
                return "old"
            return None
        if matches_old:
            new_only = {key for key in new_map if key not in old_map}
            if any(_matches_file_digest(path / rel, new_map[rel]) for rel in new_only):
                return None
            return "old"
        old_only = {key for key in old_map if key not in new_map}
        if any(_matches_file_digest(path / rel, old_map[rel]) for rel in old_only):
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
    safe_parent_chain(bound, endpoint.parent)
    if not exists(endpoint.parent) or not os.access(endpoint.parent, os.W_OK | os.X_OK):
        raise InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(endpoint.parent))
    check_removable(endpoint.parent)
    info = endpoint.lstat()
    if reparse_point(info) or stat.S_ISLNK(info.st_mode):
        raise InstallError("恢复条目不是普通文件或目录，已停止：{}".format(endpoint))
    check_removable(endpoint)
    if stat.S_ISDIR(info.st_mode) and not os.access(endpoint, os.W_OK | os.X_OK):
        raise InstallError("恢复目录缺少写入或执行权限，已保留暂存目录：{}".format(endpoint))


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
                raise InstallError("恢复目标状态异常，已保留暂存目录：{}".format(second))
            if second not in created and exists(second):
                _check_recovery_endpoint(prefix, pending, second)
            else:
                bound = pending if second.is_relative_to(pending) else prefix
                safe_parent_chain(bound, second.parent)
                if not exists(second.parent) or not os.access(second.parent, os.W_OK | os.X_OK):
                    raise InstallError("恢复所需目录缺少写入或执行权限，已保留暂存目录：{}".format(second.parent))
                check_removable(second.parent)
            if second == prefix / LAUNCHER and staged_launcher is not None:
                staged_path = prefix / staged_launcher
                if exists(staged_path):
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
        safe_parent_chain(bound, second.parent)
        ancestor = second.parent
        while not exists(ancestor):
            ancestor = ancestor.parent
        if not os.access(ancestor, os.W_OK | os.X_OK):
            raise InstallError("恢复目标目录缺少写入或执行权限，已保留暂存目录：{}".format(ancestor))
        check_removable(ancestor)
        if second in created or (second not in vacated and exists(second)):
            raise InstallError("恢复目标已有文件，已保留暂存目录：{}".format(second))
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
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
        raise InstallError("恢复暂存文件不是普通文件或为符号链接，已停止：{}".format(source))
    rel_path = source.relative_to(root_label_path)
    item = _VerifiedFile(
        rel=rel_path.as_posix(),
        rel_path=rel_path,
        dev=info.st_dev,
        ino=info.st_ino,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
        expected_kind="file",
        expected_hash=expected_hash,
    )
    issue = _unlink_verified_file(
        root_label_path,
        item,
        verify_identity=True,
        prefix=prefix,
    )
    if issue is not None:
        raise InstallError("恢复清理源文件失败：{}".format(source))


def _preserve_cross_volume_source(
    prefix: Path,
    pending: Path,
    source: Path,
    expected_hash: str,
    rel_under_pending: Path,
    *,
    external_preserved: Optional[list[Path]] = None,
) -> tuple[Path, bool]:
    _recover_preserved_source_record_temp(prefix, pending, source, expected_hash)
    rec_path = pending / PRESERVED_SOURCE_RECORD
    parsed_record = _parse_preserved_source_record(prefix, rec_path) if exists(rec_path) else None
    if exists(rec_path) and parsed_record is None:
        if not regular(rec_path):
            raise InstallError("跨卷恢复归档记录不是普通文件，已停止：{}".format(rec_path))
        if not _matches_file_digest(source, expected_hash):
            raise InstallError("跨卷恢复归档记录损坏且源对象无法安全重建：{}".format(source))
        _unlink_verified_regular_file(rec_path, pending)
    if not _matches_file_digest(source, expected_hash):
        archived = _archive_concurrent_capture(
            pending,
            source,
            rel_under_pending,
            prefix=prefix,
            external_preserved=external_preserved,
        )
        return archived, True

    if exists(rec_path):
        parsed = parsed_record
        if parsed is None:  # pragma: no cover - invalid records are removed above
            raise InstallError("跨卷恢复归档记录格式不受支持：{}".format(rec_path))
        prev_arch, _, _, prev_root = parsed
        prev_arch_dir = prev_root / prev_arch.relative_to(prev_root).parts[0]
        if not exists(prev_arch):
            with suppress(OSError, InstallError):
                safe_parent_chain(prev_root, prev_arch.parent)
                _cleanup_empty_dirs_up_to(prev_arch.parent, prev_arch_dir)
            _unlink_verified_replaced_source(
                rec_path,
                digest(rec_path.read_bytes()),
                pending,
                prefix=prefix,
            )
        elif not _matches_file_digest(prev_arch, expected_hash):
            captured = _archive_concurrent_capture(
                pending,
                prev_arch,
                rel_under_pending,
                prefix=prefix,
                external_preserved=external_preserved,
            )
            with suppress(OSError, InstallError):
                safe_parent_chain(prev_root, prev_arch.parent)
                _cleanup_empty_dirs_up_to(prev_arch.parent, prev_arch_dir)
            _unlink_verified_replaced_source(
                rec_path,
                digest(rec_path.read_bytes()),
                pending,
                prefix=prefix,
            )
            return captured, True
        else:
            return prev_arch, False

    vol_root = preserved_directory(prefix, source=source)
    archive_dir = vol_root / f"{PRESERVED_PREFIX}{uuid.uuid4().hex}"
    archive_file = archive_dir / rel_under_pending
    safe_parent_chain(vol_root.parent, vol_root)
    created: list[Path] = []
    rec_created = False
    try:
        for directory in (archive_dir, *_parent_dirs_between(archive_dir, archive_file.parent)):
            if not exists(directory):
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
        _write_preserved_source_record(prefix, pending, payload)
        rec_created = True
        _fsync_archive_move(archive_file.parent, vol_root, source.parent)
        rename_exclusive(source, archive_file)
        _fsync_archive_move(archive_file.parent, vol_root, source.parent)
    except BaseException:
        if not exists(archive_file):
            if rec_created and exists(rec_path):
                with suppress(OSError, InstallError):
                    _unlink_verified_replaced_source(
                        rec_path,
                        digest(rec_path.read_bytes()),
                        pending,
                        prefix=prefix,
                    )
            for directory in reversed(created):
                with suppress(OSError):
                    directory.rmdir()
        raise

    if not _matches_file_digest(archive_file, expected_hash):
        captured = _archive_concurrent_capture(
            pending,
            archive_file,
            rel_under_pending,
            prefix=prefix,
            external_preserved=external_preserved,
        )
        with suppress(OSError, InstallError):
            safe_parent_chain(vol_root, archive_file.parent)
            _cleanup_empty_dirs_up_to(archive_file.parent, archive_dir)
        with suppress(OSError, InstallError):
            if exists(rec_path):
                _unlink_verified_replaced_source(
                    rec_path,
                    digest(rec_path.read_bytes()),
                    pending,
                    prefix=prefix,
                )
        return captured, True
    return archive_file, False


@dataclass(frozen=True)
class _SlotRestoreContext:
    kind: str
    saved: Path
    staged: Path
    backup_launcher: Optional[Path] = None
    archive_paths: tuple[Path, ...] = ()


def _execute_recovery_ops(
    ops: list[_RecoveryOp],
    *,
    cleanup_root: Path,
    prefix: Optional[Path] = None,
    old_files: Optional[dict[str, str]] = None,
    new_files: Optional[dict[str, str]] = None,
    concurrent_modified: Optional[set[Path]] = None,
    slot_contexts: Optional[dict[Path, _SlotRestoreContext]] = None,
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
        while not exists(parent) and parent != cleanup_root:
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
        expected_src_hash = digest(src.read_bytes()) if src_is_edit else None

        def matches_restored(path: Path) -> bool:
            if not src_is_edit:
                return _matches_expected_slot_file(path, slot_kind, old_files)
            assert expected_src_hash is not None
            return _matches_file_digest(path, expected_src_hash)

        def dispose_temp_copy(copy_path: Path, expected_hash: str) -> bool:
            """Unlink an untouched temp copy, or archive it if modified concurrently."""
            if not exists(copy_path):
                return False
            if _matches_file_digest(copy_path, expected_hash):
                try:
                    _unlink_verified_replaced_source(
                        copy_path,
                        expected_hash,
                        copy_path.parent,
                        prefix=prefix,
                    )
                    return False
                except (OSError, InstallError):
                    if not exists(copy_path):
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
                    or (exists(source_path) and not _matches_file_digest(source_path, copy_expected_hash))
                ):
                    if exists(source_path):
                        _archive_concurrent_capture(
                            cleanup_root,
                            source_path,
                            rel_under_pending,
                            prefix=prefix,
                            external_preserved=external_preserved,
                        )
            elif exists(source_path):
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
            _write_copy_with_metadata(copy_source, target_copy, raw)
            created_temp_copies.append((target_copy, expected_h, target_copy.parent))

        def note_if_source_edited_before_copy(expected_h: str) -> None:
            nonlocal src_is_edit, expected_src_hash
            if not src_is_edit and expected_h != old_files[LAUNCHER.as_posix()]:
                concurrent_modified.add(live)
                src_is_edit = True
                expected_src_hash = expected_h

        def finish_if_live_missing() -> bool:
            nonlocal expected_src_hash, src_is_edit
            if exists(live):
                return False
            publish_src = src
            copied_src = False
            copied_h: Optional[str] = None
            try:
                rename_exclusive(publish_src, live)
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
                    copy_slot = live.parent / f"{STAGED_LAUNCHER_PREFIX}{uuid.uuid4().hex}"
                raw = src.read_bytes()
                expected_h = digest(raw)
                note_if_source_edited_before_copy(expected_h)
                copied_h = expected_h
                if exists(copy_slot):
                    if _matches_file_digest(copy_slot, expected_h):
                        publish_src = copy_slot
                    elif _matches_expected_slot_file(copy_slot, "launcher", new_files):
                        _unlink_verified_replaced_source(
                            copy_slot,
                            new_files[LAUNCHER.as_posix()],
                            copy_slot.parent,
                            prefix=prefix,
                        )
                        stage_exdev_copy(src, copy_slot, raw, expected_h)
                        publish_src = copy_slot
                    else:
                        raise InstallError("暂存启动器含未验证内容，已停止：{}".format(copy_slot)) from error
                else:
                    stage_exdev_copy(src, copy_slot, raw, expected_h)
                    publish_src = copy_slot
                copied_src = True
                try:
                    rename_exclusive(publish_src, live)
                except FileExistsError:
                    assert copied_h is not None
                    archive_source_with_copy(src, publish_src, copied_h)
                    concurrent_modified.add(live)
                    return True
            if not src_is_edit and not _matches_expected_slot_file(live, slot_kind, old_files):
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
                _exchange_slot(src, live, slot_kind)
                swapped = True
            except OSError as error:
                if error.errno == errno.EXDEV and slot_kind == "launcher":
                    if staged_slot.parent != live.parent:
                        raise
                    raw = src.read_bytes()
                    expected_h = digest(raw)
                    note_if_source_edited_before_copy(expected_h)
                    copied_hash = expected_h
                    if exists(staged_slot):
                        if _matches_file_digest(staged_slot, expected_h):
                            swap_src = staged_slot
                        elif _matches_expected_slot_file(staged_slot, "launcher", new_files):
                            _unlink_verified_replaced_source(
                                staged_slot,
                                new_files[LAUNCHER.as_posix()],
                                staged_slot.parent,
                                prefix=prefix,
                            )
                            stage_exdev_copy(src, staged_slot, raw, expected_h)
                            swap_src = staged_slot
                        else:
                            raise InstallError("暂存启动器含未验证内容，已停止：{}".format(staged_slot)) from error
                    else:
                        stage_exdev_copy(src, staged_slot, raw, expected_h)
                        swap_src = staged_slot
                    copied_from_src = src
                    _exchange_slot(swap_src, live, slot_kind)
                    swapped = True
                elif slot_kind != "receipt" or error.errno not in _RENAME_SWAP_UNSUPPORTED_ERRNOS:
                    raise
            if swapped:
                if not _matches_expected_slot_file(swap_src, slot_kind, new_files):
                    if matches_restored(live):
                        _exchange_slot(swap_src, live, slot_kind)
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
                            if src_is_edit or not _matches_file_digest(copied_from_src, copied_hash):
                                _archive_concurrent_capture(
                                    cleanup_root,
                                    copied_from_src,
                                    rel_under_pending,
                                    prefix=prefix,
                                    external_preserved=external_preserved,
                                )
                    concurrent_modified.add(live)
                    return
                if not src_is_edit and not _matches_expected_slot_file(live, slot_kind, old_files):
                    concurrent_modified.add(live)
                completed.append(("swap", swap_src, live))
                if copied_from_src is not None:
                    assert copied_hash is not None
                    deferred_preserved_sources.append((copied_from_src, copied_hash, live, rel_under_pending))
                if (
                    (swap_src == saved_dest or swap_src in ctx.archive_paths)
                    and staged_slot != swap_src
                    and not exists(staged_slot)
                ):
                    try:
                        mkdirs_for_target(staged_slot)
                        rename_exclusive(swap_src, staged_slot)
                        completed.append(("move", swap_src, staged_slot))
                        if prefix is not None and swap_src in ctx.archive_paths:
                            _cleanup_archive_source_dirs_if_moved(prefix, swap_src)
                    except OSError as move_err:
                        if move_err.errno != errno.EXDEV:
                            raise
                return

        if sys.platform not in {"darwin", "win32"}:
            raise InstallError("当前平台不支持排他文件切换，已停止原地恢复。")

        if finish_if_live_missing():
            return
        if slot_kind == "launcher":
            if staged_slot.parent != live.parent:
                raise InstallError("跨卷恢复启动器缺少同卷暂存路径：{}".format(live))
            if exists(staged_slot) and staged_slot != swap_src and staged_slot != src:
                if _matches_expected_slot_file(staged_slot, "launcher", new_files):
                    _unlink_verified_replaced_source(
                        staged_slot,
                        new_files[LAUNCHER.as_posix()],
                        staged_slot.parent,
                        prefix=prefix,
                    )
                elif (
                    ctx.backup_launcher is None
                    or ctx.backup_launcher == swap_src
                    or ctx.backup_launcher == src
                    or exists(ctx.backup_launcher)
                ):
                    raise InstallError("暂存启动器含未验证内容，已停止：{}".format(staged_slot))
            if staged_slot != swap_src and staged_slot != src and not exists(staged_slot):
                evict_path = staged_slot
            elif (
                ctx.backup_launcher is not None
                and ctx.backup_launcher != swap_src
                and ctx.backup_launcher != src
                and not exists(ctx.backup_launcher)
            ):
                evict_path = ctx.backup_launcher
            else:
                evict_path = live.parent / f"{STAGED_LAUNCHER_PREFIX}{uuid.uuid4().hex}"
        else:
            if staged_slot != swap_src and staged_slot != src and not exists(staged_slot):
                evict_path = staged_slot
            else:
                evict_path = cleanup_root / f".recover-evict-{uuid.uuid4().hex}-{live.name}"

        mkdirs_for_target(evict_path)
        if sys.platform == "win32":
            # Like publication, rollback must capture the displaced bytes in
            # the same operation. A restart can reconcile both journal slots.
            replace_file_with_backup(swap_src, live, evict_path)
            irreversible_replace = True
            captured_hash = _verified_slot_digest(evict_path, slot_kind, new_files)
            if captured_hash is None:
                captured = evict_path
                if matches_restored(live):
                    replace_file_with_backup(evict_path, live, swap_src)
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
            rename_exclusive(live, evict_path)
        except FileNotFoundError:
            if finish_if_live_missing():
                return
            raise

        def archive_receipt(path: Path) -> None:
            _archive_concurrent_capture(
                cleanup_root, path, rel_under_pending,
                prefix=prefix, external_preserved=external_preserved,
            )

        if not _matches_expected_slot_file(evict_path, slot_kind, new_files):
            try:
                rename_exclusive(evict_path, live)
            except FileExistsError:
                archive_receipt(evict_path)
            archive_receipt(swap_src)
            concurrent_modified.add(live)
            return
        try:
            rename_exclusive(swap_src, live)
        except FileExistsError:
            archive_receipt(swap_src)
            if exists(evict_path):
                cur_evict_hash = _verified_slot_digest(evict_path, slot_kind, new_files)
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
                if not exists(live):
                    rename_exclusive(evict_path, live)
            raise

        completed.append(("move", live, evict_path))
        completed.append(("move", swap_src, live))
        if prefix is not None and swap_src in ctx.archive_paths:
            _cleanup_archive_source_dirs_if_moved(prefix, swap_src)

        if exists(evict_path):
            post_evict_hash = _verified_slot_digest(evict_path, slot_kind, new_files)
            if post_evict_hash is None:
                vacated = False
                try:
                    rename_exclusive(live, swap_src)
                    vacated = True
                except OSError:
                    pass
                if vacated:
                    completed.pop()
                    completed.pop()
                    try:
                        rename_exclusive(evict_path, live)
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
        if not src_is_edit and not _matches_expected_slot_file(live, slot_kind, old_files):
            concurrent_modified.add(live)

    try:
        for kind, first, second in ops:
            if kind in {"restore", "restore_edit"}:
                restore_versioned_slot(first, second, src_is_edit=(kind == "restore_edit"))
                continue
            if kind == "swap":
                rename_swap(first, second)
                completed.append((kind, first, second))
                continue
            if kind == "rmdir_empty":
                first.rmdir()
                completed.append((kind, first, second))
                continue
            mkdirs_for_target(second)
            try:
                rename_exclusive(first, second)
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
            if not exists(path):
                continue
            if conflict_live is not None and conflict_rel is not None and concurrent_modified is not None:
                if _matches_file_digest(path, expected_hash):
                    try:
                        _unlink_verified_replaced_source(
                            path,
                            expected_hash,
                            label_root,
                            prefix=prefix,
                        )
                        continue
                    except (OSError, InstallError):
                        if not exists(path):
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
                _unlink_verified_replaced_source(
                    path,
                    expected_hash,
                    label_root,
                    prefix=prefix,
                )
        for src_path, expected_h, conflict_live, conflict_rel in deferred_preserved_sources:
            if not exists(src_path):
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
    except (OSError, InstallError, KeyboardInterrupt):
        if not irreversible_replace:
            for kind, first, second in reversed(completed):
                with suppress(OSError, InstallError):
                    if kind == "swap":
                        if slot_contexts and second in slot_contexts:
                            _exchange_slot(first, second, slot_contexts[second].kind)
                        else:
                            rename_swap(first, second)
                    elif kind == "move":
                        rename_exclusive(second, first)
            for copy_path, expected_h, label_root in reversed(created_temp_copies):
                with suppress(OSError, InstallError):
                    if exists(copy_path):
                        _unlink_verified_replaced_source(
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


def _verified_slot_digest(path: Path, kind: str, files: dict[str, str]) -> Optional[str]:
    try:
        if not regular(path):
            return None
        if kind == "receipt" and path.lstat().st_size > 1024 * 1024:
            return None
        raw = path.read_bytes()
        if kind == "receipt":
            if _checked_receipt_object(_load_json_bytes(raw, "安装清单")) != files:
                return None
            return digest(raw)
        key = LAUNCHER.as_posix() if kind == "launcher" else (APP / "main.py").as_posix()
        file_digest = digest(raw)
        return file_digest if file_digest == files[key] else None
    except (OSError, InstallError, UnicodeError, ValueError):
        return None


def _matches_expected_slot_file(path: Path, kind: str, files: dict[str, str]) -> bool:
    return _verified_slot_digest(path, kind, files) is not None


def _code_dir_matches_files(code_dir: Path, code_rel: Path, files: dict[str, str]) -> bool:
    try:
        code_prefix = APP / code_rel
        expected = {
            Path(relative).relative_to(code_prefix).as_posix(): value
            for relative, value in files.items()
            if Path(relative).is_relative_to(code_prefix)
        }
        info = code_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
            return False
        allowed_subdirs = set() if code_rel == Path("daily_fortune") else {code_dir / "daily_fortune"}
        actual: set[str] = set()
        for current, directories, names in os.walk(code_dir, followlinks=False):
            for name in directories:
                subdir = Path(current) / name
                if subdir not in allowed_subdirs:
                    return False
                sub_info = subdir.lstat()
                if not stat.S_ISDIR(sub_info.st_mode) or stat.S_ISLNK(sub_info.st_mode) or reparse_point(sub_info):
                    return False
            actual.update((Path(current) / name).relative_to(code_dir).as_posix() for name in names)
        if actual != expected.keys():
            return False
        return all(_matches_file_digest(code_dir / rel, expected_hash) for rel, expected_hash in expected.items())
    except (OSError, InstallError, UnicodeError):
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
    safe_parent_chain(pending, archive_root)
    archive_root.mkdir(mode=0o700, exist_ok=True)
    target = archive_root / rel_under_pending
    if exists(target):
        target = target.with_name(f"{target.name}-{uuid.uuid4().hex}")
    safe_parent_chain(archive_root, target.parent)
    created_sub: list[Path] = []
    for directory in _parent_dirs_between(archive_root, target.parent):
        if not exists(directory):
            directory.mkdir(mode=0o700)
            if sys.platform != "win32":
                os.chmod(directory, 0o700)
            created_sub.append(directory)
    try:
        rename_exclusive(source, target)
    except OSError as error:
        for directory in reversed(created_sub):
            with suppress(OSError):
                directory.rmdir()
        if error.errno != errno.EXDEV:
            raise
        eff_prefix = prefix
        if eff_prefix is None:
            eff_prefix = pending.parents[2] if pending.parent.name == BASE.name and len(pending.parents) >= 3 else pending.parent
        def register_external(path: Path) -> None:
            _record_external_preserved(archive_root, path)
            if external_preserved is not None and path not in external_preserved:
                external_preserved.append(path)
        ext_target = _archive_preserved_on_source_volume(
            eff_prefix,
            source,
            rel_under_pending,
            before_move=register_external,
        )
        return ext_target
    if prefix is not None:
        _cleanup_archive_source_dirs_if_moved(prefix, source)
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

    safe_parent_chain(prefix, live.parent)
    if not regular(live):
        raise InstallError("文件已改动、缺失或为符号链接：{}".format(live))
    if sys.platform == "darwin":
        swapped = False
        try:
            _exchange_slot(staged_source, live, kind, publishing=True)
            swapped = True
        except OSError as error:
            if kind != "receipt" or error.errno not in _RENAME_SWAP_UNSUPPORTED_ERRNOS:
                raise
        if swapped:
            if not _matches_expected_slot_file(staged_source, kind, old_files):
                if _matches_expected_slot_file(live, kind, new_files):
                    _exchange_slot(staged_source, live, kind)
                    if not _matches_expected_slot_file(staged_source, kind, new_files):
                        archived = _archive_concurrent_capture(
                            pending,
                            staged_source,
                            saved_dest.relative_to(pending),
                            prefix=prefix,
                        )
                        raise _ConcurrentModificationError(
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
                raise _ConcurrentModificationError(
                    "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
                )
            safe_parent_chain(pending, saved_dest.parent)
            try:
                rename_exclusive(staged_source, saved_dest)
            except OSError as error:
                if error.errno != errno.EXDEV or kind != "launcher":
                    raise
                swap_captured_raw = staged_source.read_bytes()
                if digest(swap_captured_raw) != old_files[LAUNCHER.as_posix()]:
                    if _matches_expected_slot_file(live, kind, new_files):
                        _exchange_slot(staged_source, live, kind)
                        if _matches_expected_slot_file(staged_source, kind, new_files):
                            raise _ConcurrentModificationError(
                                "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
                            ) from error
                    archived = _archive_concurrent_capture(
                        pending,
                        staged_source,
                        saved_dest.relative_to(pending),
                        prefix=prefix,
                    )
                    raise _ConcurrentModificationError(
                        "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将另一份修改归档至恢复目录（{}）".format(
                            live,
                            format_archived_label(archived),
                        )
                    ) from error
                _write_copy_with_metadata(staged_source, saved_dest, swap_captured_raw)
                archived_old = _archive_launcher_on_volume(prefix, staged_source, backup_id=backup_id)
                if not _matches_expected_slot_file(archived_old, kind, old_files):
                    raise _ConcurrentModificationError(
                        "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
                    ) from error
            return

    if sys.platform not in {"darwin", "win32"}:
        raise InstallError("当前平台不支持排他文件切换，已停止原地更新。")

    safe_parent_chain(pending, saved_dest.parent)
    if sys.platform == "win32":
        if (
            not _matches_expected_slot_file(live, kind, old_files)
            or not _matches_expected_slot_file(staged_source, kind, new_files)
        ):
            raise _ConcurrentModificationError(
                "受管文件在原子切换前发生变化，已停止更新：{}".format(live)
            )
        replace_file_with_backup(staged_source, live, saved_dest)
        if (
            not _matches_expected_slot_file(saved_dest, kind, old_files)
            or not _matches_expected_slot_file(live, kind, new_files)
        ):
            raise _ConcurrentModificationError(
                "受管文件在 Windows 原子切换期间发生变化，已停止更新：{}".format(live)
            )
        return

    # Only the non-executable receipt may use two exclusive renames.
    assert kind == "receipt"
    rename_exclusive(live, saved_dest)
    if not _matches_expected_slot_file(saved_dest, kind, old_files):
        try:
            rename_exclusive(saved_dest, live)
        except FileExistsError as conflict:
            archived = _archive_concurrent_capture(
                pending,
                saved_dest,
                saved_dest.relative_to(pending),
                prefix=prefix,
            )
            raise _ConcurrentModificationError(
                "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将先前修改归档至恢复目录（{}）".format(
                    live,
                    format_archived_label(archived),
                )
            ) from conflict
        raise _ConcurrentModificationError("受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live))

    try:
        rename_exclusive(staged_source, live)
    except FileExistsError as conflict:
        archived = _archive_concurrent_capture(
            pending,
            saved_dest,
            saved_dest.relative_to(pending),
            prefix=prefix,
        )
        raise _ConcurrentModificationError(
            "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将旧副本归档至恢复目录（{}）".format(
                live,
                format_archived_label(archived),
            )
        ) from conflict

    def restore_edited_capture(edit_path: Path) -> None:
        vacated = False
        try:
            rename_exclusive(live, staged_source)
            vacated = True
        except OSError:
            pass
        if vacated and _matches_expected_slot_file(staged_source, kind, new_files):
            try:
                rename_exclusive(edit_path, live)
            except FileExistsError as conflict:
                archived = _archive_concurrent_capture(
                    pending,
                    edit_path,
                    saved_dest.relative_to(pending),
                    prefix=prefix,
                )
                raise _ConcurrentModificationError(
                    "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将先前修改归档至恢复目录（{}）".format(
                        live,
                        format_archived_label(archived),
                    )
                ) from conflict
            raise _ConcurrentModificationError(
                "受管文件在更新期间被外部修改，已中止更新并保留修改：{}".format(live)
            )
        if vacated:
            try:
                rename_exclusive(staged_source, live)
            except OSError:
                with suppress(OSError, InstallError):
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
        raise _ConcurrentModificationError(
            "受管文件在更新期间发生并发写入冲突，已保留当前文件（{}）并将先前修改归档至恢复目录（{}）".format(
                live,
                format_archived_label(archived),
            )
        )

    if not _matches_expected_slot_file(saved_dest, kind, old_files):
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
        if _matches_expected_slot_file(live, kind, old_files):
            return None
        if concurrent_abort and exists(live) and regular(live):
            concurrent_modified.add(live)
            return None
        raise InstallError("文件已改动、缺失或为符号链接：{}".format(live))

    def collect_modified_candidates(cands: list[Path] | tuple[Path, ...]) -> list[Path]:
        found: list[Path] = []
        seen: set[Path] = set()
        for cand in cands:
            if (
                cand not in seen
                and exists(cand)
                and regular(cand)
                and not _matches_expected_slot_file(cand, kind, old_files)
                and not _matches_expected_slot_file(cand, kind, new_files)
            ):
                seen.add(cand)
                found.append(cand)
        return found

    if exists(live) and _matches_expected_slot_file(live, kind, old_files):
        live_mod_cands = collect_modified_candidates((saved, *extra_bin_temps))
        if live_mod_cands and pending_root is not None and concurrent_archives is not None:
            rel_under_pending = saved.relative_to(pending_root)
            for cand in live_mod_cands:
                concurrent_archives.append((cand, rel_under_pending))
            concurrent_modified.add(live)
            return None
        if (
            exists(saved)
            and saved != staged
            and not exists(staged)
            and not _matches_expected_slot_file(saved, kind, old_files)
            and _matches_expected_slot_file(saved, kind, new_files)
        ):
            return ("move", saved, staged)
        return None

    live_is_new = exists(live) and _matches_expected_slot_file(live, kind, new_files)
    live_missing = not exists(live)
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
            if exists(cand) and _matches_expected_slot_file(cand, kind, old_files):
                return ("restore", cand, live)
        label = "安装清单在操作期间发生变化：{}" if kind == "receipt" else "文件已改动、缺失或为符号链接：{}"
        raise InstallError(label.format(live if exists(live) else saved))

    old_cands = [
        cand
        for cand in (*extra_bin_temps, saved, staged)
        if exists(cand) and _matches_expected_slot_file(cand, kind, old_files)
    ]
    mod_cands = collect_modified_candidates((saved, *extra_bin_temps, staged))
    if old_cands:
        if regular(live) and pending_root is not None and concurrent_archives is not None:
            rel_under_pending = saved.relative_to(pending_root)
            for cand in (*old_cands, *mod_cands):
                concurrent_archives.append((cand, rel_under_pending))
            concurrent_modified.add(live)
            return None
        raise InstallError("文件已改动、缺失或为符号链接：{}".format(live))
    if mod_cands and regular(live) and pending_root is not None and concurrent_archives is not None:
        rel_under_pending = saved.relative_to(pending_root)
        for cand in mod_cands:
            concurrent_archives.append((cand, rel_under_pending))
        concurrent_modified.add(live)
        return None
    if regular(live) and not exists(saved):
        concurrent_modified.add(live)
        return None
    raise InstallError("文件已改动、缺失或为符号链接：{}".format(live))


def _reconcile_preserved_source_record(
    prefix: Path,
    pending: Path,
    concurrent_modified: set[Path],
    external_preserved: list[Path],
    preserved_sources: list[Path],
    expected_launcher_hash: Optional[str] = None,
) -> None:
    rec_path = pending / PRESERVED_SOURCE_RECORD
    if not exists(rec_path):
        return
    parsed = _parse_preserved_source_record(prefix, rec_path)
    if parsed is None:
        if (
            expected_launcher_hash is not None
            and regular(rec_path)
            and _matches_file_digest(
                pending / LAUNCHER,
                expected_launcher_hash,
            )
        ):
            _unlink_verified_regular_file(rec_path, pending)
            return
        raise InstallError("跨卷恢复归档记录损坏：{}".format(rec_path))
    arch_file, exp_hash, slot, matched_root = parsed
    arch_dir = matched_root / arch_file.relative_to(matched_root).parts[0]
    if exists(arch_file):
        safe_parent_chain(matched_root, arch_file.parent)
        if _matches_file_digest(arch_file, exp_hash):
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
    with suppress(OSError, InstallError):
        safe_parent_chain(matched_root, arch_file.parent)
        _cleanup_empty_dirs_up_to(arch_file.parent, arch_dir)
    _unlink_verified_replaced_source(
        rec_path,
        digest(rec_path.read_bytes()),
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
    if not exists(conflict_root):
        return
    unattributed_historical: list[Path] = []
    historical_conflicts: list[Path] = []
    for ext_path in _read_external_preserved_records(
        prefix,
        pending,
        unattributed_historical=unattributed_historical,
        historical_conflicts=historical_conflicts,
    ):
        _record_external_preserved(conflict_root, ext_path)
        if ext_path not in external_preserved:
            external_preserved.append(ext_path)
        concurrent_modified.add(prefix / LAUNCHER)
    for historical_path in historical_conflicts:
        concurrent_modified.add(prefix / LAUNCHER)
    for historical_path in unattributed_historical:
        _record_historical_external_pending(conflict_root, historical_path)
        _record_historical_external_preserved(conflict_root, historical_path)
        concurrent_modified.add(prefix / LAUNCHER)
    reported_paths = set(
        _read_preserved_path_record(
            conflict_root,
            HISTORICAL_EXTERNAL_REPORTED_RECORD,
            "历史保留已提示路径",
        )
    )
    for historical_path in _read_preserved_path_record(
        conflict_root,
        HISTORICAL_EXTERNAL_PENDING_RECORD,
        "历史保留待提示路径",
    ):
        if historical_path in reported_paths:
            _remove_historical_external_pending(conflict_root, historical_path)
            continue
        validated_historical = _validated_preserved_path(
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
                    safe_parent_chain(prefix, historical_path.parent)
                except (OSError, RuntimeError, InstallError):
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
                _record_historical_external_reported(
                    conflict_root,
                    historical_path,
                )
                _remove_historical_external_pending(
                    conflict_root,
                    historical_path,
                )
                continue
            raise InstallError(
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
        _record_historical_external_reported(
            conflict_root,
            validated_historical,
        )
        _remove_historical_external_pending(
            conflict_root,
            historical_path,
        )
    for root_dir, _, filenames in os.walk(conflict_root, followlinks=False):
        for filename in filenames:
            full = Path(root_dir) / filename
            if full.parent == conflict_root and filename in _CONFLICT_METADATA_RECORDS:
                continue
            rel = full.relative_to(conflict_root)
            slot = _managed_slot_for_archived_relative(rel, old_files)
            if slot is not None:
                concurrent_modified.add(prefix / slot)


def _emit_preserved_sources(preserved_sources: list[Path] | tuple[Path, ...], *, stream=None) -> None:
    out = sys.stdout if stream is None else stream
    seen: set[Path] = set()
    for path in preserved_sources:
        if path in seen or not exists(path):
            continue
        seen.add(path)
        print("跨卷恢复已保留原启动器对象至：{}".format(path), file=out)


def _raise_recovered_concurrent_abort(
    prefix: Path,
    pending: Path,
    *,
    journal: _Journal,
    old_files: dict[str, str],
    new_files: dict[str, str],
    concurrent_modified: set[Path],
    external_preserved: tuple[Path, ...] = (),
    preserved_sources: tuple[Path, ...] = (),
) -> None:
    managed_targets = {prefix / rel for rel in old_files} | {prefix / RECEIPT}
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
        if live_path in managed_targets and regular(live_path):
            collect(live_path, is_live=True)
    for ext_path in external_preserved:
        collect(ext_path, is_live=False)
    for ext_path in _read_external_preserved_records(prefix, pending):
        collect(ext_path, is_live=False)
    for src_path in preserved_sources:
        collect(src_path, is_live=False)
    conflict_root = pending / ".preserved-concurrent-edit"
    if exists(conflict_root):
        for root_dir, _, filenames in os.walk(conflict_root, followlinks=False):
            for filename in sorted(filenames):
                candidate = Path(root_dir) / filename
                if candidate.parent == conflict_root and filename in _CONFLICT_METADATA_RECORDS:
                    continue
                if regular(candidate):
                    collect(candidate, is_live=False)
    has_internal = any(
        item.is_relative_to(pending) for item in conflict_delivery_paths
    )
    conflict_delivery_id = _ensure_conflict_transaction_id(
        pending,
        journal,
        write_marker=has_internal,
    )
    _stage_conflict_delivery(
        prefix,
        pending,
        conflict_delivery_paths,
        transaction_id=conflict_delivery_id,
        old_files=old_files,
        live_paths=live_delivery_paths,
    )
    retired_dest = retire_change(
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
    _replay_conflict_deliveries(prefix)
    surviving: list[Path] = []
    detail_root = retired_dest if retired_dest is not None else pending
    if retired_dest is not None:
        retired_conflict_root = retired_dest / ".preserved-concurrent-edit"
        if exists(retired_conflict_root):
            for root_dir, _, filenames in os.walk(retired_conflict_root, followlinks=False):
                for filename in sorted(filenames):
                    if (
                        filename in _CONFLICT_METADATA_RECORDS
                        and Path(root_dir) == retired_conflict_root
                    ):
                        continue
                    surviving.append(Path(root_dir) / filename)
        for ext_path in _read_external_preserved_records(prefix, retired_dest):
            if exists(ext_path):
                surviving.append(ext_path)
    for ext_path in external_preserved:
        if exists(ext_path):
            surviving.append(ext_path)
    for src_arch in preserved_sources:
        if exists(src_arch):
            surviving.append(src_arch)
    archived_edits: list[str] = []
    original_references: list[str] = []
    unknown_files: list[str] = []
    seen_surviving: set[Path] = set()
    for item in surviving:
        if item in seen_surviving:
            continue
        seen_surviving.add(item)
        role, _slot, _original_hash = _classify_conflict_file(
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
        live_role, _live_slot, _live_orig = _classify_conflict_file(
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
        and exists(retired_dest / ".preserved-concurrent-edit")
    ):
        summary_parts.append("冲突目录已保留至：{}".format(retired_dest))
    has_preserved_summary = bool(
        archived_edits or original_references or unknown_files
        or (retired_dest is not None and exists(retired_dest / ".preserved-concurrent-edit"))
    )
    if has_preserved_summary:
        guidance = "请人工比对上述位置与现行文件后，按原清单恢复受管文件，再重试 install / update / uninstall。"
    else:
        guidance = "请核对并恢复受管文件后重试。"
    raise _ConcurrentModificationError(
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
    journal: _Journal,
    old_files: dict[str, str],
    new_files: dict[str, str],
    launcher_changed: bool,
    concurrent_modified: set[Path],
    external_preserved: list[Path],
    preserved_sources: list[Path],
) -> None:
    if not launcher_changed or not exists(saved_launcher):
        return
    archived_p, was_mod = _preserve_cross_volume_source(
        prefix,
        pending,
        saved_launcher,
        old_files[LAUNCHER.as_posix()],
        LAUNCHER,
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
    journal: _Journal,
    old_files: dict[str, str],
    new_files: dict[str, str],
    *,
    concurrent_abort: bool = False,
) -> str:
    old_rid = _release_id_for_files(old_files)
    new_rid = _release_id_for_files(new_files)
    assert new_rid is not None
    old_code_rel = _code_dir_relative(old_files)
    new_code_rel = _code_dir_relative(new_files)
    code_changed = old_code_rel != new_code_rel
    launcher_key = LAUNCHER.as_posix()
    main_key = (APP / "main.py").as_posix()
    main_changed = old_files[main_key] != new_files[main_key]
    launcher_changed = old_files[launcher_key] != new_files[launcher_key]
    archive_cands = _launcher_archive_candidates(prefix, journal.backup_id)

    live_app = prefix / APP
    saved_app = pending / APP.name
    if not exists(live_app) and exists(saved_app) and _slot_version(saved_app, Path(APP.name), old_files, new_files) in {"old", "same"}:
        live_launcher = prefix / LAUNCHER
        saved_launcher = pending / LAUNCHER
        live_receipt = prefix / RECEIPT
        saved_receipt = pending / RECEIPT.name
        safe_parent_chain(prefix, live_app.parent)
        safe_parent_chain(prefix, live_launcher.parent)
        safe_parent_chain(prefix, live_receipt.parent)
        safe_parent_chain(pending, saved_app)
        if exists(saved_launcher):
            safe_parent_chain(pending, saved_launcher.parent)
        if exists(saved_receipt):
            safe_parent_chain(pending, saved_receipt.parent)
        bin_temps = (
            *archive_cands,
            *(
                prefix / rel
                for rel in (journal.backup_launcher, journal.staged_launcher)
                if rel is not None
            ),
        )
        for bin_temp in bin_temps:
            if exists(bin_temp):
                safe_parent_chain(prefix, bin_temp.parent)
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
        staged_launcher_fallback = pending / "new" / LAUNCHER
        staged_receipt = pending / "new" / RECEIPT.name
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
            evacuation_slots.append(LAUNCHER)
        if receipt_op is not None and (
            receipt_op[0] in {"restore", "restore_edit"} or receipt_op[2] == staged_receipt
        ):
            evacuation_slots.append(Path(RECEIPT.name))
        evacuation_root = (
            _writable_evacuation_root(pending, evacuation_slots)
            if evacuation_slots
            else pending / "new"
        )
        staged_launcher_path = (
            prefix / journal.staged_launcher
            if journal.staged_launcher is not None
            else evacuation_root / LAUNCHER
        )
        evac_receipt = evacuation_root / RECEIPT.name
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
        _quarantine_extra_app_entries(
            saved_app,
            old_files,
            pending / ".preserved-from-app",
            trusted_root=pending,
        )
        backup_launcher_path = prefix / journal.backup_launcher if journal.backup_launcher is not None else None
        slot_contexts = {
            live_launcher: _SlotRestoreContext(
                kind="launcher",
                saved=saved_launcher,
                staged=staged_launcher_path,
                backup_launcher=backup_launcher_path,
                archive_paths=archive_cands,
            ),
            live_receipt: _SlotRestoreContext(
                kind="receipt",
                saved=saved_receipt,
                staged=evac_receipt,
            ),
        }
        _remove_committed_marker(prefix)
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
            if exists(cand):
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
        if check_installation(prefix, allow_pending=True) != old_files:
            raise InstallError("恢复后的安装清单校验失败。")
        retire_change(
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
    live_launcher = prefix / LAUNCHER
    saved_launcher = pending / LAUNCHER
    live_main = live_app / "main.py"
    saved_main = saved_app / "main.py"
    staged_main = pending / "new" / "app" / "main.py"
    staged_launcher_fallback = pending / "new" / LAUNCHER
    bin_temps = (
        *archive_cands,
        *(
            prefix / rel
            for rel in (journal.backup_launcher, journal.staged_launcher)
            if rel is not None
        ),
    )
    live_receipt = prefix / RECEIPT
    saved_receipt = pending / RECEIPT.name
    staged_receipt = pending / "new" / RECEIPT.name

    # Validate trusted parent chains before inspecting, quarantining, or moving anything.
    safe_parent_chain(prefix, live_app)
    safe_parent_chain(prefix, live_launcher.parent)
    safe_parent_chain(prefix, live_receipt.parent)
    for live_dir in (live_releases, live_old_code, live_new_code):
        if exists(live_dir):
            safe_parent_chain(prefix, live_dir)
    for pending_item in (
        saved_app,
        saved_old_code,
        saved_main,
        saved_launcher,
        saved_receipt,
        pending / "new",
        pending / "new" / APP.name,
        staged_main,
        staged_launcher_fallback,
        staged_receipt,
    ):
        if exists(pending_item):
            safe_parent_chain(pending, pending_item.parent)
    for bin_temp in bin_temps:
        if exists(bin_temp):
            safe_parent_chain(prefix, bin_temp.parent)

    restore_old_code = (
        code_changed
        and exists(saved_old_code)
        and not exists(live_old_code)
    )
    retaining_flat = old_rid is None and _has_flat_package(new_files)
    if retaining_flat and exists(saved_old_code) and exists(live_old_code):
        # The original package never left the live path. Only the verified
        # snapshot in the transaction is disposable, not any added files.
        _quarantine_extra_dir_entries(
            saved_old_code,
            {Path(path).name for path in old_files if _legacy_package_re().fullmatch(path)},
            pending / ".preserved-from-app", old_code_rel, trusted_root=pending,
        )
    elif code_changed and exists(saved_old_code) and exists(live_old_code):
        preserve_root = pending / ".preserved-from-app"
        safe_parent_chain(pending, preserve_root)
        preserve_root.mkdir(mode=0o700, exist_ok=True)
        preserved_code = preserve_root / old_code_rel
        if preserved_code.parent != preserve_root:
            safe_parent_chain(preserve_root, preserved_code.parent)
            preserved_code.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if exists(preserved_code):
            preserved_code = preserved_code.with_name(
                f"{preserved_code.name}-{uuid.uuid4().hex}"
            )
        rename_exclusive(saved_old_code, preserved_code)
    evacuate_new_code = code_changed and exists(live_new_code)
    remove_releases_dir = code_changed and old_rid is None and exists(live_releases)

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
        evacuation_slots.append(Path(APP.name) / new_code_rel)
    if main_op is not None and (main_op[0] in {"restore", "restore_edit"} or main_op[2] == staged_main):
        evacuation_slots.append(Path(APP.name) / "main.py")
    if (
        launcher_op is not None
        and journal.staged_launcher is None
        and (launcher_op[0] in {"restore", "restore_edit"} or launcher_op[2] == staged_launcher_fallback)
    ):
        evacuation_slots.append(LAUNCHER)
    if receipt_op is not None and (receipt_op[0] in {"restore", "restore_edit"} or receipt_op[2] == staged_receipt):
        evacuation_slots.append(Path(RECEIPT.name))
    evacuation_root = (
        _writable_evacuation_root(pending, evacuation_slots)
        if evacuation_slots
        else pending / "new"
    )
    evac_main = evacuation_root / APP.name / "main.py"
    staged_launcher_path = (
        prefix / journal.staged_launcher
        if journal.staged_launcher is not None
        else evacuation_root / LAUNCHER
    )
    evac_receipt = evacuation_root / RECEIPT.name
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
        ops.append(("move", live_new_code, evacuation_root / APP.name / new_code_rel))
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
    if _has_flat_package(old_files):
        allowed_live_app.add("daily_fortune")
    _quarantine_extra_dir_entries(
        live_app,
        allowed_live_app,
        pending / ".preserved-from-live-app",
        Path(),
        trusted_root=prefix,
    )
    if exists(live_releases):
        keep_release_names: set[str] = set()
        if old_rid is not None:
            keep_release_names.add(old_rid)
        if evacuate_new_code:
            keep_release_names.add(new_rid)
        _quarantine_extra_releases_entries(
            live_releases,
            keep_release_names,
            pending / ".preserved-from-live-app",
            trusted_root=prefix,
        )

    if restore_old_code:
        _quarantine_extra_code_entries(
            saved_old_code,
            old_code_rel,
            old_files,
            pending / ".preserved-from-app",
            trusted_root=pending,
        )
    elif exists(live_old_code):
        _quarantine_extra_code_entries(
            live_old_code,
            old_code_rel,
            old_files,
            pending / ".preserved-from-app",
            trusted_root=prefix,
            allow_modified_out=concurrent_modified if concurrent_abort else None,
        )
    if old_rid is not None and _has_flat_package(old_files):
        _quarantine_extra_code_entries(
            live_app / "daily_fortune", Path("daily_fortune"), old_files,
            pending / ".preserved-from-app", trusted_root=prefix,
            allow_modified_out=concurrent_modified if concurrent_abort else None,
        )
    if evacuate_new_code:
        _quarantine_extra_code_entries(
            live_new_code,
            new_code_rel,
            new_files,
            pending / ".preserved-from-live-app",
            trusted_root=prefix,
        )

    _remove_committed_marker(prefix)
    backup_launcher_path = prefix / journal.backup_launcher if journal.backup_launcher is not None else None
    slot_contexts = {
        live_main: _SlotRestoreContext(
            kind="main",
            saved=saved_main,
            staged=evac_main,
        ),
        live_launcher: _SlotRestoreContext(
            kind="launcher",
            saved=saved_launcher,
            staged=staged_launcher_path,
            backup_launcher=backup_launcher_path,
            archive_paths=archive_cands,
        ),
        live_receipt: _SlotRestoreContext(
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
        if exists(cand):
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
        if code_changed and (exists(live_new_code) or (old_rid is None and exists(live_releases))):
            raise InstallError("恢复后仍有未撤回的新版本目录。")
        for relative, expected_hash in old_files.items():
            path = prefix / relative
            if path in concurrent_modified:
                if not regular(path):
                    raise InstallError("受管文件不是普通文件，已停止：{}".format(path))
                continue
            check_file(path, expected_hash)
        if live_receipt not in concurrent_modified and read_receipt(live_receipt) != old_files:
            raise InstallError("安装清单在操作期间发生变化：{}".format(live_receipt))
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
    if check_installation(prefix, allow_pending=True) != old_files:
        raise InstallError("恢复后的安装清单校验失败。")
    retire_change(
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
    pending = prefix / BASE / TRANSACTION
    if not exists(pending):
        return None
    safe_parent_chain(prefix, pending)
    try:
        journal = _parse_journal(pending)
    except InstallError as error:
        raise _DamagedInstallation(str(error)) from error
    old_files = journal.old_files
    new_files = journal.new_files
    if old_files is not None and new_files is not None and _release_id_for_files(new_files) is not None:
        return _recover_versioned_update(
            prefix,
            pending,
            journal,
            old_files,
            new_files,
            concurrent_abort=concurrent_abort,
        )
    paths = change_paths(prefix, old_files, new_files)
    if old_files is None:
        assert new_files is not None
        live_slots = [(live, slot) for live, slot in reversed(paths) if exists(live)]
        need_pending_new = any(
            slot != LAUNCHER or journal.staged_launcher is None for _, slot in live_slots
        )
        evacuation_root = (
            _writable_evacuation_root(
                pending,
                [
                    slot
                    for _, slot in live_slots
                    if slot != LAUNCHER or journal.staged_launcher is None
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
                if slot == LAUNCHER and journal.staged_launcher is not None
                else evacuation_root / slot,
            )
            for live, slot in live_slots
        ]
        moves = [(live, staged) for live, _, staged in live_conflicts]
        _preflight_recovery_moves(prefix, pending, moves)
        for live, slot, _ in live_conflicts:
            _validate_slot(
                live,
                slot,
                new_files,
                pending / ".preserved-from-live-app",
                trusted_root=prefix,
            )
        _remove_committed_marker(prefix)
        _execute_recovery_moves(moves, cleanup_root=pending)
        for live, _ in paths:
            if exists(live):
                raise InstallError("恢复后的安装残留未能清理：{}".format(live))
        retire_change(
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
        if new_files is None and slot == LAUNCHER and journal.staged_launcher is not None:
            saved_path = prefix / journal.staged_launcher
        else:
            saved_path = pending / slot
        if exists(saved_path):
            if not exists(live):
                slot_actions.append(("S1", live, slot))
            elif new_files is None:
                raise InstallError("恢复目标已有文件，已保留备份：{}".format(live))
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
        elif new_files is not None and exists(live):
            staged_path = pending / "new" / slot
            try:
                staged_exists = exists(staged_path)
            except PermissionError:
                staged_exists = False
            if staged_exists:
                live_ver = _slot_version(live, slot, old_files, new_files)
                staged_ver = _slot_version(staged_path, slot, old_files, new_files)
                if staged_ver == "old" and live_ver not in {"old", "same"}:
                    slot_actions.append(("S2", live, slot))
        elif new_files is not None and not exists(live) and slot == Path(APP.name):
            candidates: list[Path] = []
            staged_path = pending / "new" / slot
            if exists(staged_path):
                candidates.append(staged_path)
            for entry in sorted(pending.iterdir()):
                if EVACUATE_APP_NAME.fullmatch(entry.name):
                    info = entry.lstat()
                    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not reparse_point(info):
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
                        and EVACUATE_APP_NAME.fullmatch(cand.name)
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
            if new_files is None and slot == LAUNCHER and journal.staged_launcher is not None:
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

    use_swap = new_files is not None and _supports_rename_swap()
    ops = build_ops(swap_enabled=use_swap)
    _preflight_recovery_ops(prefix, pending, ops, staged_launcher=journal.staged_launcher)
    for state, live, slot in slot_actions:
        if new_files is None and slot == LAUNCHER and journal.staged_launcher is not None:
            saved_path = prefix / journal.staged_launcher
            saved_root = prefix
        else:
            saved_path = pending / slot
            saved_root = pending
        staged_path = pending / "new" / slot
        if state == "S1":
            _validate_slot(saved_path, slot, old_files, pending / ".preserved-from-app", trusted_root=saved_root)
        elif state == "S1-evac":
            _validate_slot(evac_sources[slot], slot, old_files, pending / ".preserved-from-app", trusted_root=pending)
            refill = evac_refills.get(slot)
            if refill is not None:
                assert new_files is not None
                _validate_slot(refill, slot, new_files, pending / ".preserved-from-live-app", trusted_root=pending)
        elif state == "S3-dup-old":
            _validate_slot(live, slot, old_files, pending / ".preserved-from-live-app", trusted_root=prefix)
            _validate_slot(saved_path, slot, old_files, pending / ".preserved-from-app", trusted_root=saved_root)
        elif state == "S3-half":
            assert new_files is not None
            _validate_slot(saved_path, slot, new_files, pending / ".preserved-from-live-app", trusted_root=saved_root)
        elif state == "S3":
            assert new_files is not None
            _validate_slot(saved_path, slot, old_files, pending / ".preserved-from-app", trusted_root=saved_root)
            _validate_slot(live, slot, new_files, pending / ".preserved-from-live-app", trusted_root=prefix)
        elif state == "S2":
            assert new_files is not None
            _validate_slot(staged_path, slot, old_files, pending / ".preserved-from-app", trusted_root=pending)
            _validate_slot(live, slot, new_files, pending / ".preserved-from-live-app", trusted_root=prefix)
    _remove_committed_marker(prefix)
    legacy_concurrent: set[Path] = set()
    legacy_external: list[Path] = []
    legacy_preserved: list[Path] = []
    _reconcile_preserved_source_record(
        prefix,
        pending,
        legacy_concurrent,
        legacy_external,
        legacy_preserved,
        expected_launcher_hash=old_files[LAUNCHER.as_posix()],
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
        if not use_swap or error.errno not in _RENAME_SWAP_UNSUPPORTED_ERRNOS:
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
    if check_installation(prefix, allow_pending=True) != old_files:
        raise InstallError("恢复后的安装清单校验失败。")
    retire_change(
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
    if check_installation(prefix, allow_markers=True) != expected:
        raise InstallError("上次安装已提交，但当前安装清单与预期版本不一致，请检查或修复后重试。")
    verify_command([str(prefix / LAUNCHER), "--version"])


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
        raise InstallError("安装变更缺少有效的版本清单。")
    paths = change_paths(prefix, old_files, new_files)
    versioned_update = updating and new_files is not None and _release_id_for_files(new_files) is not None
    if old_files is not None:
        if check_installation(prefix, removing=uninstalling, allow_staging=True) != old_files:
            raise InstallError("安装内容在验证期间发生变化，请重试。")
        if versioned_update:
            assert new_files is not None
            old_code_rel = _code_dir_relative(old_files)
            new_code_rel = _code_dir_relative(new_files)
            code_changed = old_code_rel != new_code_rel
            main_key = (APP / "main.py").as_posix()
            launcher_key = LAUNCHER.as_posix()
            main_changed = old_files[main_key] != new_files[main_key]
            launcher_changed = old_files[launcher_key] != new_files[launcher_key]
            if not code_changed:
                old_code_prefix = APP / old_code_rel
                old_code_files = {
                    k: v for k, v in old_files.items() if Path(k).is_relative_to(old_code_prefix)
                }
                new_code_files = {
                    k: v for k, v in new_files.items() if Path(k).is_relative_to(old_code_prefix)
                }
                if old_code_files != new_code_files:
                    raise InstallError("相同版本目录的清单内容不一致。")
            if code_changed:
                (draft / "app" / old_code_rel).parent.mkdir(parents=True, exist_ok=True)
            if main_changed:
                (draft / "app").mkdir(parents=True, exist_ok=True)
            if launcher_changed:
                (draft / LAUNCHER).parent.mkdir(parents=True, exist_ok=True)
        else:
            for _, slot in paths:
                (draft / slot).parent.mkdir(parents=True, exist_ok=True)
    else:
        for live, _ in paths:
            safe_parent_chain(prefix, live.parent)
            if exists(live):
                raise InstallError("安装目标已存在，请重试：{}".format(live))
    if staged_launcher is not None:
        staged_launcher_path = prefix / staged_launcher
        safe_parent_chain(prefix, staged_launcher_path.parent)
        if new_files is not None:
            check_file(staged_launcher_path, new_files[LAUNCHER.as_posix()])
        elif exists(staged_launcher_path):
            raise InstallError("启动器暂存路径已存在：{}".format(staged_launcher_path))
    if backup_launcher is not None:
        backup_launcher_path = prefix / backup_launcher
        safe_parent_chain(prefix, backup_launcher_path.parent)
        if exists(backup_launcher_path):
            raise InstallError("启动器备份暂存路径已存在：{}".format(backup_launcher_path))
    journal_obj = _Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )
    journal_data = journal_obj.to_dict()
    journal_path = draft / JOURNAL
    if exists(journal_path):
        info = journal_path.lstat()
        if not stat.S_ISREG(info.st_mode) or reparse_point(info):
            raise InstallError("暂存恢复记录不是普通文件：{}".format(journal_path))
        if read_json(journal_path, "安装恢复记录") != journal_data:
            raise InstallError("暂存恢复记录与安装清单不一致，请重试。")
    else:
        write_new(journal_path, json.dumps(journal_data, ensure_ascii=False).encode("utf-8"), 0o600, sync=True)
    pending = prefix / BASE / TRANSACTION
    rename_exclusive(draft, pending)

    def staged_source_for(slot: Path) -> Path:
        if staged_launcher is not None and slot == LAUNCHER:
            return prefix / staged_launcher
        return pending / "new" / slot

    try:
        if versioned_update:
            assert old_files is not None and new_files is not None
            old_code_rel = _code_dir_relative(old_files)
            new_code_rel = _code_dir_relative(new_files)
            code_changed = old_code_rel != new_code_rel
            launcher_key = LAUNCHER.as_posix()
            main_key = (APP / "main.py").as_posix()
            main_changed = old_files[main_key] != new_files[main_key]
            launcher_changed = old_files[launcher_key] != new_files[launcher_key]
            if code_changed:
                live_releases = prefix / APP / "releases"
                safe_parent_chain(prefix, live_releases)
                if not exists(live_releases):
                    live_releases.mkdir(mode=0o755)
                rename_exclusive(pending / "new/app" / new_code_rel, prefix / APP / new_code_rel)
            # Switch launcher BEFORE app/main.py so a compatible Python 3.11+ interpreter handles both generations.
            if launcher_changed:
                _switch_versioned_file(
                    prefix,
                    pending,
                    kind="launcher",
                    staged_source=staged_source_for(LAUNCHER),
                    live=prefix / LAUNCHER,
                    saved_dest=pending / LAUNCHER,
                    old_files=old_files,
                    new_files=new_files,
                    backup_id=backup_id,
                )
            if main_changed:
                _switch_versioned_file(
                    prefix,
                    pending,
                    kind="main",
                    staged_source=pending / "new/app/main.py",
                    live=prefix / APP / "main.py",
                    saved_dest=pending / "app/main.py",
                    old_files=old_files,
                    new_files=new_files,
                )
            if code_changed:
                live_old_dir = prefix / APP / old_code_rel
                retired_old_dir = pending / "app" / old_code_rel
                # Legacy interpreters can still import modules by their original
                # names long after the dispatcher has taken over.
                retire_source = (
                    pending / "new/app" / old_code_rel
                    if old_code_rel == Path("daily_fortune") and _has_flat_package(new_files) else live_old_dir
                )
                rename_exclusive(retire_source, retired_old_dir)
                if not _code_dir_matches_files(retired_old_dir, old_code_rel, old_files):
                    rename_exclusive(retired_old_dir, retire_source)
                    raise _ConcurrentModificationError(
                        "受管程序目录在更新期间被外部修改，已中止更新并保留修改：{}".format(live_old_dir)
                    )
            _switch_versioned_file(
                prefix,
                pending,
                kind="receipt",
                staged_source=pending / "new" / RECEIPT.name,
                live=prefix / RECEIPT,
                saved_dest=pending / RECEIPT.name,
                old_files=old_files,
                new_files=new_files,
            )
        elif updating and _supports_rename_swap():
            fallback_start = len(paths)
            for index, (live, slot) in enumerate(paths):
                source = staged_source_for(slot)
                try:
                    rename_swap(source, live)
                except OSError as error:
                    if error.errno in _RENAME_SWAP_UNSUPPORTED_ERRNOS:
                        fallback_start = index
                        break
                    raise
                rename_exclusive(source, pending / slot)
                check_slot(pending / slot, slot, old_files)
            remaining = paths[fallback_start:]
            if remaining:
                for live, slot in remaining:
                    rename_exclusive(live, pending / slot)
                    check_slot(pending / slot, slot, old_files)
                for live, slot in remaining:
                    rename_exclusive(staged_source_for(slot), live)
        else:
            if old_files is not None:
                for live, slot in paths:
                    if uninstalling and slot == LAUNCHER and staged_launcher is not None:
                        dest = prefix / staged_launcher
                        safe_parent_chain(prefix, dest.parent)
                    else:
                        dest = pending / slot
                    rename_exclusive(live, dest)
                    check_slot(dest, slot, old_files)
            if new_files is not None:
                for live, slot in paths:
                    rename_exclusive(staged_source_for(slot), live)
        if new_files is not None:
            if check_installation(prefix, allow_pending=True) != new_files:
                raise InstallError("新安装的清单校验失败。")
            if verify_command([str(prefix / LAUNCHER), "--version"]) != version:
                raise InstallError("启动器未返回暂存版本。")
        phase = "installed" if installing else "uninstalled" if uninstalling else None
        return retire_change(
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
    except (OSError, InstallError, KeyboardInterrupt) as error:
        if not exists(pending):
            raise
        concurrent_abort = isinstance(error, _ConcurrentModificationError)
        try:
            recover_change(prefix, concurrent_abort=concurrent_abort)
        except _ConcurrentModificationError as post_error:
            if not isinstance(error, _ConcurrentModificationError):
                raise InstallError("{}（触发回滚的原因为：{}）".format(post_error, _error_text(error))) from error
            raise InstallError(str(post_error)) from error
        except (OSError, InstallError, KeyboardInterrupt) as rollback_error:
            raise InstallError("安装变更中断，恢复失败：{}。请检查恢复目录：{}".format(
                _error_text(rollback_error), pending)) from error
        outcome = "已撤销未完成的安装" if installing else "已恢复原版本"
        if isinstance(error, KeyboardInterrupt):
            print("{}。".format(outcome), file=sys.stderr)
            raise
        raise InstallError("{}。{}。".format(_error_text(error), outcome)) from error


def update(prefix):
    if sys.platform not in {"darwin", "win32"}:
        raise InstallError("保留备份的原地更新目前支持 macOS 和 Windows。")
    base = prefix / BASE
    launcher = prefix / LAUNCHER
    old_files = check_installation(prefix)
    payloads = application_payloads()
    new_files = {relative: digest(content) for relative, content in payloads.items()}
    # A flat process predating this installer has no lease or snapshot. Keep
    # exactly its original package under receipt control until uninstall.
    flat_re = _legacy_package_re()
    flat_files = {k: v for k, v in old_files.items() if flat_re.fullmatch(k)}
    new_files.update(flat_files)
    launcher_key = LAUNCHER.as_posix()
    launcher_hash = old_files[launcher_key]
    replacement = None
    candidate = launcher_bytes(prefix)
    if digest(candidate) != launcher_hash:
        replacement = candidate
    if replacement is None:
        verify_command([str(launcher), "--version"])
    else:
        launcher_hash = digest(replacement)
    new_files[launcher_key] = launcher_hash
    if new_files == old_files:
        print("已安装的程序与当前源码一致。")
        return
    if not os.access(base, os.W_OK | os.X_OK):
        raise InstallError("更新所需目录缺少写入、执行权限：{}".format(base))

    staged_launcher_rel: Optional[str] = None
    backup_launcher_rel: Optional[str] = None
    backup_id = uuid.uuid4().hex
    if replacement is not None:
        staged_launcher_rel = (LAUNCHER.parent / (STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
        backup_launcher_rel = (LAUNCHER.parent / (STAGED_LAUNCHER_PREFIX + uuid.uuid4().hex)).as_posix()
    with prepare_change(
        prefix,
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher_rel,
        backup_launcher=backup_launcher_rel,
        backup_id=backup_id,
    ) as draft:
        stage = draft / "new"
        for relative, content in payloads.items():
            target = stage / Path(relative).relative_to(BASE)
            target.parent.mkdir(parents=True, exist_ok=True)
            write_new(target, content, 0o644)
        if flat_files and _release_id_for_files(old_files) is None:
            package = prefix / APP / "daily_fortune"
            safe_parent_chain(prefix, package)
            flat_backup = stage / "app/daily_fortune"
            flat_backup.mkdir()
            for relative, expected in flat_files.items():
                source = prefix / relative
                check_file(source, expected)
                _write_copy_with_metadata(source, flat_backup / source.name, source.read_bytes())
                check_file(flat_backup / source.name, expected)
        write_new(stage / RECEIPT.name, receipt_bytes(new_files), 0o600)
        if replacement is not None and staged_launcher_rel is not None:
            staged_launcher_path = prefix / staged_launcher_rel
            safe_parent_chain(prefix, staged_launcher_path.parent)
            write_new(staged_launcher_path, replacement, 0o755)
        version = verify_application(stage / "app")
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
    launcher_archive = _find_launcher_archive(prefix, backup_id)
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
    for entry in backup_directory(prefix).iterdir():
        match = BACKUP_UUID_NAME.fullmatch(entry.name)
        if match is not None:
            info = entry.lstat()
            if stat.S_ISDIR(info.st_mode) and not reparse_point(info):
                backups.append((info.st_mtime_ns, entry, match.group("id")))
    backups.sort(reverse=True)
    removed = 0
    for _, backup, backup_id in backups[BACKUPS_KEPT:]:
        try:
            journal = _parse_journal(backup)
            inspection = _verified_cleanup_subset(backup, journal, root_label=backup.name)
            if inspection.unknown or _delete_verified_tree(backup, inspection):
                continue
            launcher = _find_launcher_archive(prefix, backup_id)
            if launcher is not None and journal.old_files is not None and _matches_file_digest(
                launcher, journal.old_files[LAUNCHER.as_posix()],
            ):
                _remove_owned_file(launcher)
                _cleanup_empty_launcher_archive_dirs(prefix, backup_id)
        except (OSError, InstallError):
            continue
        removed += 1
    if removed:
        print("已清理 {} 份较早的备份，保留最近 {} 份。".format(removed, BACKUPS_KEPT))


def _discard_os_metadata(prefix: Path) -> None:
    if not exists(prefix / RECEIPT) and not exists(prefix / STATE):
        return  # The directory is not ours yet.
    releases = prefix / APP / "releases"
    directories = [prefix / BASE, prefix / APP, prefix / APP / "daily_fortune", releases]
    with suppress(OSError):
        directories += [path for entry in releases.iterdir() for path in (entry, entry / "daily_fortune")]
    for directory in directories:
        with suppress(OSError, InstallError):
            safe_parent_chain(prefix, directory)
            for name in OS_METADATA_NAMES:
                if regular(directory / name):
                    (directory / name).unlink()


def _reinstall(prefix: Path) -> None:
    """Move an installation that cannot be verified aside, then install afresh.

    Nothing is deleted and state/ is never touched. If the new installation
    fails, the previous files are moved back.
    """
    base = prefix / BASE
    bin_dir = prefix / LAUNCHER.parent
    launcher = prefix / LAUNCHER
    safe_parent_chain(prefix, base)
    safe_parent_chain(prefix, bin_dir)
    if not exists(base):
        raise InstallError("没有找到可修复的安装，请先执行 {}：{}".format(INSTALL_SCRIPT, base))
    if exists(launcher) and not (regular(launcher) and b"DAILY_FORTUNE_HOME" in launcher.read_bytes()):
        raise InstallError("命令文件不是由安装器生成，拒绝替换：{}".format(launcher))
    kept = {STATE.name, PRESERVED_DIR}
    if WINDOWS:
        kept |= {bin_dir.name, LOCK_NAME, BACKUPS, BIN_BACKUPS_DIR, BIN_PRESERVED_DIR}
    sources = [entry for entry in sorted(base.iterdir()) if entry.name not in kept]
    # Notices about earlier conflicts point at files that are archived here.
    for name in (CONFLICT_DELIVERY_PENDING_RECORD, CONFLICT_DELIVERY_REPORTED_RECORD):
        if exists(base / PRESERVED_DIR / name):
            sources.append(base / PRESERVED_DIR / name)
    if exists(bin_dir):
        leftovers = ("daily-fortune-launcher-", "daily-fortune-unlink-guard-")
        sources += [
            entry for entry in sorted(bin_dir.iterdir())
            if entry == launcher or (entry.name.startswith(".") and entry.name.lstrip(".").startswith(leftovers))
        ]

    archive = preserved_directory(prefix, source=base) / (PRESERVED_PREFIX + uuid.uuid4().hex)
    moved: list[tuple[Path, Path]] = []
    try:
        archive.mkdir(mode=0o700)
        for source in sources:
            relative = source.relative_to(base if source.is_relative_to(base) else prefix)
            target = archive / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                rename_exclusive(source, target)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                target = _move_to_on_volume_archive(
                    prefix,
                    source,
                    primary_root=prefix / BIN_PRESERVED_DIR,
                    fallback_root=bin_dir / BIN_PRESERVED_DIR,
                    subdir_name=archive.name,
                    rel_under_archive=relative,
                )
            moved.append((source, target))
        install(prefix)
    except BaseException:
        for source, target in reversed(moved):
            with suppress(OSError):
                rename_exclusive(target, source)
            _cleanup_empty_dirs_up_to(target.parent, next(p for p in target.parents if p.name == archive.name))
        with suppress(OSError):
            archive.rmdir()
        if exists(archive):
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
    except (OSError, InstallError) as error:
        if not enabled:
            raise
        print("常规更新无法继续：{}".format(error), file=sys.stderr)
        _reinstall(prefix)


def _update_command(prefix: Path, *, repair: bool = False) -> str:
    command = ".\\update.ps1" if WINDOWS else "sh update.sh"
    if repair:
        command += " -Repair" if WINDOWS else " --repair"
    with suppress(OSError, InstallError):
        if prefix == prefix_path(default_prefix()):
            return command
    if WINDOWS:
        return "{} -Prefix {}".format(command, powershell_quote(prefix))
    return "{} --prefix {}".format(command, shlex.quote(str(prefix)))


def default_prefix():
    if WINDOWS:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            app_data = Path(local_app_data)
            if not app_data.is_absolute():
                raise InstallError("LOCALAPPDATA 必须是绝对路径。")
            return app_data / COMMAND
    try:
        home = Path.home()
    except (OSError, RuntimeError) as error:
        raise InstallError("无法确定用户主目录：{}".format(error)) from error
    if not home.is_absolute():
        raise InstallError("用户主目录必须是绝对路径。")
    if not WINDOWS:
        return home / ".local"
    return home / "AppData/Local" / COMMAND


def _has_valid_pending_conflict_delivery(prefix: Path) -> bool:
    preserved_dir = prefix / BASE / PRESERVED_DIR
    pending_record = preserved_dir / CONFLICT_DELIVERY_PENDING_RECORD
    if not exists(pending_record):
        return False
    try:
        safe_parent_chain(prefix, preserved_dir)
        info = preserved_dir.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or reparse_point(info):
            return False
        if not regular(pending_record):
            return False
        entries = _read_conflict_delivery_entries(
            prefix,
            CONFLICT_DELIVERY_PENDING_RECORD,
            "冲突待提示记录",
        )
    except (OSError, InstallError, UnicodeError):
        return False
    return bool(entries)


def _has_recoverable_windows_state(prefix: Path) -> bool:
    if not regular(prefix / LOCK_NAME):
        return False
    base = prefix / BASE
    if not exists(base):
        return False
    try:
        base_info = base.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(base_info.st_mode) or reparse_point(base_info):
        return False
    if (
        exists(base / TRANSACTION)
        or _has_pending_install_marker(prefix)
        or _is_valid_committed_marker(base / COMMITTED_MARKER)
        or _has_valid_pending_conflict_delivery(prefix)
    ):
        return True
    staging = base / STAGING
    if exists(staging):
        try:
            staging_info = staging.lstat()
            if stat.S_ISDIR(staging_info.st_mode) and not reparse_point(staging_info):
                _parse_journal(staging)
                return True
        except (OSError, InstallError, UnicodeError):
            pass
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return False
    for entry in entries:
        if MARKER_TMP_NAME.fullmatch(entry.name):
            try:
                info = entry.lstat()
                if not stat.S_ISREG(info.st_mode) or reparse_point(info):
                    continue
                _, raw = _read_marker_temp_bytes(entry)
                if _is_disposable_marker_temp(prefix, raw):
                    return True
            except (OSError, InstallError):
                continue
            continue
        if INIT_INSTALL_NAME.fullmatch(entry.name) or INIT_CHANGE_NAME.fullmatch(entry.name):
            try:
                info = entry.lstat()
                if stat.S_ISDIR(info.st_mode) and not reparse_point(info):
                    return True
            except OSError:
                continue
            continue
        if _parse_bin_cleanup_record(entry) is not None:
            return True
        if not CLEANUP_UUID_NAME.fullmatch(entry.name):
            continue
        try:
            info = entry.lstat()
            if not stat.S_ISDIR(info.st_mode) or reparse_point(info):
                continue
            if not any(entry.iterdir()):
                return True
            _parse_journal(entry)
            return True
        except (OSError, InstallError, UnicodeError):
            continue
    return False


def _handle_committed_action(prefix: Path, action, committed: _CommittedAction) -> bool:
    if committed.action == "installed":
        if action is install:
            expected = _expected_install_files(prefix)
            if committed.files is None or committed.files == expected:
                _verify_committed_install(prefix, expected)
                _remove_pending_install_marker(prefix)
                _remove_committed_marker(prefix)
                _print_install_complete(prefix)
                return True
            if check_installation(prefix, allow_markers=True) != committed.files:
                raise InstallError("上次安装已提交，但当前安装清单与提交记录不一致，请检查或修复后重试。")
            verify_command([str(prefix / LAUNCHER), "--version"])
            _remove_pending_install_marker(prefix)
            _remove_committed_marker(prefix)
            return False
        actual = check_installation(prefix, allow_markers=True)
        if committed.files is not None and actual != committed.files:
            raise InstallError("上次安装已提交，但当前安装清单与提交记录不一致，请检查或修复后重试。")
        _remove_pending_install_marker(prefix)
        _remove_committed_marker(prefix)
        return False
    if exists(prefix / APP) or exists(prefix / LAUNCHER) or exists(prefix / RECEIPT):
        raise InstallError("卸载记录与当前安装状态不一致，请检查后重试。")
    check_base(prefix, allow_committed=True)
    _remove_pending_install_marker(prefix)
    _remove_committed_marker(prefix)
    if action is uninstall:
        _print_uninstall_complete(prefix)
        return True
    return False


def main():
    if WINDOWS:
        # Windows PowerShell and redirected output can use a legacy code page.
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="今日运势的离线用户目录安装器")
    actions = {"install": ("安装", install), "uninstall": ("卸载", uninstall), "update": ("更新", update)}
    parser.add_argument("action", choices=actions)
    location = r"%%LOCALAPPDATA%%\daily-fortune" if WINDOWS else "~/.local"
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
        prefix = prefix_path(args.prefix if args.prefix is not None else default_prefix())
        if prefix == prefix.parent:
            raise InstallError("不能以系统根目录作为安装根目录。")
        if action is install and WINDOWS:
            # A conflict in an unrelated directory must not create an install lock.
            if not _has_recoverable_windows_state(prefix):
                check_install_target(prefix)
            prefix_existed = exists(prefix)
            lock_existed = exists(prefix / LOCK_NAME)
            try:
                prefix.mkdir(parents=True)
            except FileExistsError:
                pass
            else:
                created_prefix = not prefix_existed
        with installation_lock(prefix), _reinstalling_on_failure(prefix, args.repair):
            _discard_os_metadata(prefix)
            _recover_unlink_preserved_notices(prefix)
            _replay_conflict_deliveries(prefix)
            if _has_uncommitted_initial_install(prefix):
                _ensure_pending_install_marker(prefix)
                if action is install:
                    lock_existed = True
            cleanup = _cleanup_stale_staging(prefix)
            recovered = recover_change(prefix)
            _cleanup_orphan_bin_unlink_artifacts(prefix)
            committed = _read_committed_marker(prefix) if recovered is None else None
            if (
                recovered is None
                and committed is None
                and (cleanup.staging_outcome == "reverted_install" or _has_pending_install_marker(prefix))
                and not exists(prefix / APP)
                and not exists(prefix / RECEIPT)
            ):
                recovered = "reverted_install"
            if recovered is None and committed is not None:
                if _handle_committed_action(prefix, action, committed):
                    return 0
            if recovered == "reverted_install":
                if action is uninstall:
                    if exists(prefix / APP) or exists(prefix / LAUNCHER) or exists(prefix / RECEIPT):
                        raise InstallError("未完成安装仍有残留目标，尚未完成卸载，请检查后重试。")
                    check_base(prefix)
                    _remove_pending_install_marker(prefix)
                    print("已撤销上次未完成的首次安装，当前已无已安装程序。")
                    _print_uninstall_complete(prefix)
                    return 0
                if action is update:
                    _ensure_pending_install_marker(prefix)
                    print("已撤销上次未完成的首次安装，继续使用当前源码安装。")
                    install(prefix)
                    return 0
                _ensure_pending_install_marker(prefix)
                lock_existed = True
                print("已撤销上次未完成的首次安装，继续安装。")
            elif recovered:
                print("已恢复上次未完成的安装变更。")
            elif cleanup.staging_outcome == "cleaned_staging":
                print("已清理上次未完成的安装暂存。")
            action(prefix)
    except (OSError, InstallError) as error:
        if action is install and WINDOWS and prefix is not None:
            _cleanup_failed_windows_install(prefix, created_prefix, lock_existed)
        print("{}失败：{}".format(label, error), file=sys.stderr)
        if prefix is not None:
            if action is install and exists(prefix / APP):
                print("此处已有安装。更新请运行 {}；程序文件缺失或损坏时运行 {}。".format(
                    _update_command(prefix), _update_command(prefix, repair=True)), file=sys.stderr)
            elif isinstance(error, _DamagedInstallation):
                print("请在源码目录运行 {} 修复，再重试。现有程序文件会先归档，抽签记录不受影响。".format(
                    _update_command(prefix, repair=True)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if action is install and WINDOWS and prefix is not None:
            _cleanup_failed_windows_install(prefix, created_prefix, lock_existed)
        print("{}已中断。".format(label), file=sys.stderr)
        return 130
    return 0


def _cleanup_failed_windows_install(prefix, created_prefix, lock_existed):
    if not lock_existed:
        lock = prefix / LOCK_NAME
        if regular(lock):
            with suppress(OSError):
                lock.unlink()
    if created_prefix:
        with suppress(OSError):
            prefix.rmdir()


if __name__ == "__main__":
    sys.exit(main())
