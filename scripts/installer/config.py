"""Shared installer constants, exceptions, dataclasses, and path helpers."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Optional

SOURCE_FILE = str(Path(__file__).resolve().parents[2] / "scripts" / "manage_install.py")


WINDOWS = sys.platform == "win32"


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


def _is_plain_dir(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not reparse_point(info)


def _is_plain_reg(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode) and not reparse_point(info)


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


def _encode_marker(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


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


class _ConcurrentModificationError(InstallError):
    pass


@dataclass(frozen=True)
class _ConflictDeliveryResolution:
    status: str  # matched | changed | restored_original | unverified_legacy | unverified_legacy_mismatch | ambiguous | missing
    path: Optional[Path] = None
    candidates: tuple[Path, ...] = ()
    observed_hash: Optional[str] = None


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

    @classmethod
    def from_stat(
        cls,
        rel_path: Path,
        info: os.stat_result,
        *,
        expected_kind: str = "file",
        expected_hash: Optional[str] = None,
        expected_receipt: Optional[dict[str, str]] = None,
        expected_journal: Optional[dict[str, object]] = None,
        rel: Optional[str] = None,
    ) -> "_VerifiedFile":
        return cls(
            rel=rel if rel is not None else rel_path.as_posix(),
            rel_path=rel_path,
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind=expected_kind,
            expected_hash=expected_hash,
            expected_receipt=expected_receipt,
            expected_journal=expected_journal,
        )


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
    cleaned_records: bool = False


@dataclass(frozen=True)
class _BinCleanupOutcome:
    status: str  # "cleaned" | "unlink_failed" | "unverified"
    rel_path: str
    issue: Optional[str] = None
    matched_hash: Optional[str] = None


@dataclass(frozen=True)
class _SlotRestoreContext:
    kind: str
    saved: Path
    staged: Path
    backup_launcher: Optional[Path] = None
    archive_paths: tuple[Path, ...] = ()
