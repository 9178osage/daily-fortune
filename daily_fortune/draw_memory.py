"""Remember successful daily draws across processes and restarts."""

import re
from contextlib import contextmanager
from datetime import date, timedelta
import os
import shlex
import stat
import sys

from ._state import sync_directory

if os.name == "nt":
    import errno
    import msvcrt
    import time

    from ._windows import open_state_file
else:
    import fcntl


class DrawMemoryError(Exception):
    pass


DRAW_HISTORY_DAYS = 400
DRAW_MARKER = re.compile(r"drawn-([0-9]{4}-[0-9]{2}-[0-9]{2})\Z")


def _prune_old_markers(directory, day):
    try:
        # Retain DRAW_HISTORY_DAYS calendar days including `day` itself.
        cutoff = day - timedelta(days=DRAW_HISTORY_DAYS - 1)
    except OverflowError:
        cutoff = date.min
    removed = False
    for path in directory.iterdir():
        match = DRAW_MARKER.fullmatch(path.name)
        if not match:
            continue
        try:
            marker_day = date.fromisoformat(match.group(1))
            info = path.lstat()
        except (OSError, ValueError):
            continue
        reparse = (
            os.name == "nt"
            and bool(
                getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            )
        )
        if marker_day < cutoff and stat.S_ISREG(info.st_mode) and not reparse:
            path.unlink(missing_ok=True)
            removed = True
    return removed


@contextmanager
def _lock_marker(marker):
    fd = marker.fileno()
    try:
        if sys.platform == "win32":
            # Windows locks a range from the current position, even for an empty file.
            while True:
                try:
                    getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_NBLCK"), 1)
                    break
                except OSError as exc:
                    if exc.errno != errno.EACCES:
                        raise
                    time.sleep(0.05)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        raise DrawMemoryError(f"无法锁定今日抽签记录（{exc.strerror}）。") from exc
    try:
        yield
    finally:
        if sys.platform == "win32":
            try:
                marker.seek(0)
                getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_UNLCK"), 1)
            except OSError as exc:
                raise DrawMemoryError(f"无法解锁今日抽签记录（{exc.strerror}）。") from exc


@contextmanager
def daily_draw(directory, day):
    """Hold the date lock through output and mark it only after a successful flush."""
    if os.name != "nt":
        try:
            dir_info = directory.lstat()
        except OSError as exc:
            raise DrawMemoryError(f"无法检查状态目录权限（{exc.strerror or exc}）。") from exc
        if not stat.S_ISDIR(dir_info.st_mode):
            raise DrawMemoryError("状态目录不能是符号链接，且必须是目录。")
        if stat.S_IMODE(dir_info.st_mode) & 0o077:
            raise DrawMemoryError(
                f"状态目录权限过宽，请将其设置为仅当前用户可访问（chmod 700 {shlex.quote(str(directory))}）。"
            )
    path = directory / f"drawn-{day.isoformat()}"
    try:
        if sys.platform == "win32":
            fd = open_state_file(path, writable=True)
        else:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        raise DrawMemoryError(f"无法打开今日抽签记录（{exc.strerror or exc}）。") from exc

    with os.fdopen(fd, "r+b", buffering=0) as marker:
        if not stat.S_ISREG(os.fstat(marker.fileno()).st_mode):
            raise DrawMemoryError("抽签记录必须是普通文件。")
        if os.name != "nt" and stat.S_IMODE(os.fstat(marker.fileno()).st_mode) & 0o077:
            raise DrawMemoryError("抽签记录权限过宽，请将其设置为仅当前用户可访问（0600）。")
        with _lock_marker(marker):
            try:
                flag = marker.read(2)
            except OSError as exc:
                raise DrawMemoryError(f"无法读取今日抽签记录（{exc.strerror}）。") from exc
            if flag not in (b"", b"1"):
                raise DrawMemoryError("今日抽签记录格式异常。")

            first_draw = not flag
            if first_draw:
                try:
                    pruned = _prune_old_markers(directory, day)
                    if pruned:
                        sync_directory(directory)
                except OSError as exc:
                    raise DrawMemoryError(f"无法清理过期抽签记录（{exc.strerror or exc}）。") from exc
            yield first_draw

            # An empty file left after interrupted output still counts as undrawn.
            if first_draw:
                try:
                    if marker.write(b"1") != 1:
                        raise DrawMemoryError("无法保存今日抽签记录。")
                    os.fsync(marker.fileno())
                    sync_directory(directory)
                except OSError as exc:
                    raise DrawMemoryError(f"无法保存今日抽签记录（{exc.strerror}）。") from exc
