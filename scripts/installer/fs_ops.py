"""Locking, atomic file replacement, metadata copy, and archive filesystem ops."""
from contextlib import contextmanager, suppress
import ctypes
from ctypes import wintypes
import errno
import os
from pathlib import Path
import stat
import sys
import time
from typing import Any, Callable, Optional
import uuid
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from . import config as _cfg


def _wait_for_lock(try_lock: Callable[[], object]) -> None:
    deadline = time.monotonic() + _cfg.LOCK_WAIT_SECONDS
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
            raise _cfg.InstallError(
                "等待其他安装、更新或卸载任务超过 {} 秒，已停止。请确认它们已结束后重试。".format(_cfg.LOCK_WAIT_SECONDS)
            )
        if not announced:
            print("正在等待其他安装、更新或卸载任务结束……", file=sys.stderr, flush=True)
            announced = True
        time.sleep(0.2)


@contextmanager
def installation_lock(prefix):
    base = prefix / _cfg.BASE
    if _cfg.WINDOWS:
        _cfg.safe_parent_chain(prefix, base)
        if not base.is_dir():
            raise _cfg.InstallError("没有找到安装目录，请先执行 {}：{}".format(_cfg.INSTALL_SCRIPT, base))
        lock = base / _cfg.LOCK_NAME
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
    if not _cfg.WINDOWS:
        raise _cfg.InstallError("Windows 安装锁只能在 Windows 上打开。")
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
            raise _cfg.InstallError("安装锁必须是普通文件，且不能是重解析点：{}".format(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def _errno_set(*names: str) -> frozenset[int]:
    return frozenset(
        value
        for name in names
        if isinstance((value := getattr(errno, name, None)), int)
    )


RENAME_SWAP = 0x00000002


RENAME_EXCL = 0x00000004


_RENAME_SWAP_UNSUPPORTED_ERRNOS: frozenset[int] = _errno_set(
    "ENOTSUP", "EOPNOTSUPP", "EINVAL", "ENOSYS",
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
        if _cfg.exists(target):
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
    if not stat.S_ISREG(src_info.st_mode) or stat.S_ISLNK(src_info.st_mode) or _cfg.reparse_point(src_info):
        raise _cfg.InstallError("替换源文件不是普通文件或为符号链接，已停止：{}".format(src_path))
    dst_info = dst_path.lstat()
    if not stat.S_ISREG(dst_info.st_mode) or stat.S_ISLNK(dst_info.st_mode) or _cfg.reparse_point(dst_info):
        raise _cfg.InstallError("替换目标不是普通文件或为符号链接，已停止：{}".format(dst_path))
    if _cfg.exists(backup_path):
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
        if code == 1177 and not _cfg.exists(dst_path) and _cfg.regular(backup_path):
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
        if stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
            raise _cfg.InstallError("交换路径为符号链接或重解析点，已停止：{}".format(path))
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
        if not _cfg.regular(path) or path.lstat().st_nlink != 1:
            raise _cfg.InstallError("入口不是独立普通文件，已停止原子切换：{}".format(path))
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
            raise _cfg.InstallError("文件系统不支持原子切换入口，已保留原文件：{}".format(target)) from error
        raise


_XATTR_NOFOLLOW = 0x0001


_XATTR_UNSUPPORTED_ERRNOS: frozenset[int] = _errno_set("ENOTSUP", "EOPNOTSUPP", "ENOSYS")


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
                raise _cfg.InstallError(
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
                raise _cfg.InstallError(
                    "无法读取源文件扩展属性列表（{}）：{}".format(os.strerror(err), src_label)
                )
            return [name for name in buf.raw[:got].split(b"\0") if name]
        raise _cfg.InstallError("读取源文件扩展属性列表时属性长度持续变化：{}".format(src_label))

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
                raise _cfg.InstallError(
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
                raise _cfg.InstallError(
                    "无法读取扩展属性 {}（{}）：{}".format(attr_label, os.strerror(err), path_obj)
                )
            return vbuf.raw[:vgot]
        raise _cfg.InstallError("读取扩展属性 {} 时属性值长度持续变化：{}".format(attr_label, path_obj))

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
                raise _cfg.InstallError(
                    "目标卷不支持扩展属性，无法保留属性 {}：{}".format(attr_label, dst_label)
                )
            raise _cfg.InstallError(
                "无法写入扩展属性 {}（{}）：{}".format(attr_label, os.strerror(err), dst_label)
            )
        readback = read_value(dst_arg, dst_label, name)
        if readback != value:
            raise _cfg.InstallError(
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
        raise _cfg.InstallError("无法读取源文件扩展属性列表（{}）：{}".format(detail, src_label)) from error
    for attr in attrs:
        attr_label = attr.decode("utf-8", errors="replace") if isinstance(attr, bytes) else str(attr)
        try:
            value = os_getxattr(src_ref, attr, follow_symlinks=False) if use_nofollow else os_getxattr(src_ref, attr)
        except OSError as error:
            detail = error.strerror or os.strerror(error.errno or errno.EIO)
            raise _cfg.InstallError("无法读取扩展属性 {}（{}）：{}".format(attr_label, detail, src_label)) from error
        try:
            if use_nofollow:
                os_setxattr(dst_ref, attr, value, follow_symlinks=False)
            else:
                os_setxattr(dst_ref, attr, value)
        except OSError as error:
            if error.errno in _XATTR_UNSUPPORTED_ERRNOS:
                raise _cfg.InstallError(
                    "目标卷不支持扩展属性，无法保留属性 {}：{}".format(attr_label, dst_label)
                ) from error
            detail = error.strerror or os.strerror(error.errno or errno.EIO)
            raise _cfg.InstallError("无法写入扩展属性 {}（{}）：{}".format(attr_label, detail, dst_label)) from error
        try:
            readback = os_getxattr(dst_ref, attr, follow_symlinks=False) if use_nofollow else os_getxattr(dst_ref, attr)
        except OSError as error:
            detail = error.strerror or os.strerror(error.errno or errno.EIO)
            raise _cfg.InstallError("无法读回扩展属性 {}（{}）：{}".format(attr_label, detail, dst_label)) from error
        if readback != value:
            raise _cfg.InstallError("扩展属性 {} 写入后读回校验不一致：{}".format(attr_label, dst_label))


def _bind_darwin_xattr_fns(fd_mode: bool) -> tuple[Any, Any, Any]:
    libc = ctypes.CDLL(None, use_errno=True)
    first_arg: Any = ctypes.c_int if fd_mode else ctypes.c_char_p
    prefix = "f" if fd_mode else ""
    list_fn = getattr(libc, f"{prefix}listxattr")
    list_fn.argtypes = (first_arg, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int)
    list_fn.restype = ctypes.c_ssize_t
    get_fn = getattr(libc, f"{prefix}getxattr")
    get_fn.argtypes = (
        first_arg,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    )
    get_fn.restype = ctypes.c_ssize_t
    set_fn = getattr(libc, f"{prefix}setxattr")
    set_fn.argtypes = (
        first_arg,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    )
    set_fn.restype = ctypes.c_int
    return list_fn, get_fn, set_fn


def _copy_posix_xattrs(source: Path, target: Path) -> None:
    if sys.platform == "darwin":
        listxattr, getxattr, setxattr = _bind_darwin_xattr_fns(False)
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
        flistxattr, fgetxattr, fsetxattr = _bind_darwin_xattr_fns(True)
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
        raise _cfg.InstallError(
            "无法读取文件访问控制列表（{}）：{}".format(os.strerror(error or errno.EIO), label)
        )
    try:
        length = ctypes.c_ssize_t()
        ctypes.set_errno(0)
        text = acl_to_text(acl, ctypes.byref(length))
        if not text or length.value < 0:
            error = ctypes.get_errno() or errno.EIO
            raise _cfg.InstallError(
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
        raise _cfg.InstallError(
            "无法复制文件访问控制列表（{} -> {}）：{}".format(
                src_label,
                dst_label,
                os.strerror(error),
            )
        )
    if _darwin_acl_bytes_fd(src_fd, src_label) != _darwin_acl_bytes_fd(dst_fd, dst_label):
        raise _cfg.InstallError("文件访问控制列表写入后读回校验不一致：{}".format(dst_label))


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
        raise _cfg.InstallError("无法恢复目标文件权限：{}".format(target))


def _write_copy_with_metadata(source: Path, target: Path, raw: bytes) -> None:
    src_mode = stat.S_IMODE(source.lstat().st_mode) if sys.platform != "win32" else 0o600
    initial_mode = (src_mode | 0o600) if sys.platform != "win32" else 0o600
    _cfg.write_new(target, raw, initial_mode, sync=True)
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
                    raise _cfg.InstallError("无法恢复目标文件权限：{}".format(target))
                os.fsync(fd)
            finally:
                os.close(fd)
    except BaseException:
        with suppress(OSError):
            target.unlink()
        raise


def _atomic_replace_bytes(
    temp: Path,
    destination: Path,
    raw: bytes,
    parent_dir: Path,
    *,
    mode: int = 0o600,
) -> None:
    _cfg.write_new(temp, raw, mode, sync=True)
    try:
        os.replace(temp, destination)
        _fsync_dir_required(parent_dir)
    except BaseException:
        with suppress(OSError):
            if _cfg.exists(temp):
                temp.unlink()
        raise


def _fsync_dir_required(directory: Path) -> None:
    if sys.platform == "win32":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError as error:
        raise _cfg.InstallError("无法打开目录以同步持久化（{}）：{}".format(directory, error)) from error
    try:
        os.fsync(fd)
    except OSError as error:
        raise _cfg.InstallError("无法同步目录持久化（{}）：{}".format(directory, error)) from error
    finally:
        os.close(fd)


def _fsync_archive_move(
    target_parent: Path,
    archive_root: Path,
    source_parent: Path,
) -> None:
    if not target_parent.is_relative_to(archive_root):
        raise _cfg.InstallError("归档目标不在预期目录内：{}".format(target_parent))
    current = target_parent
    while True:
        _fsync_dir_required(current)
        if current == archive_root:
            break
        current = current.parent
    _fsync_dir_required(archive_root.parent)
    _fsync_dir_required(source_parent)


def backup_directory(prefix):
    base = prefix / _cfg.BASE
    if _cfg.WINDOWS:
        directory = base / _cfg.BACKUPS
        _cfg.safe_parent_chain(prefix, directory)
        directory.mkdir(exist_ok=True)
        return directory
    return base.parent


def _fallback_preserved_directory(prefix: Path) -> Path:
    fallback = prefix / _cfg.BASE / _cfg.PRESERVED_DIR
    _cfg.safe_parent_chain(prefix, fallback)
    if _cfg.exists(fallback):
        info = fallback.lstat()
        if not stat.S_ISDIR(info.st_mode) or _cfg.reparse_point(info):
            raise _cfg.InstallError("保留目录不是普通目录或为符号链接，已停止：{}".format(fallback))
        return fallback
    fallback.mkdir(mode=0o700, exist_ok=True)
    return fallback


def preserved_directory(prefix: Path, *, source: Optional[Path] = None) -> Path:
    source_dev: Optional[int] = None
    ref = source if source is not None else prefix / _cfg.BASE
    try:
        if _cfg.exists(ref):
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
            and not _cfg.reparse_point(info)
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
    destination = target_dir / (_cfg.PRESERVED_PREFIX + uuid.uuid4().hex)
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
        fallback_dest = fallback / (_cfg.PRESERVED_PREFIX + uuid.uuid4().hex)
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
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or _cfg.reparse_point(info):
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
    backup_subdir = f"{_cfg.BACKUP_PREFIX}{backup_id}"
    return (
        prefix / _cfg.BIN_BACKUPS_DIR / backup_subdir / _cfg.LAUNCHER,
        prefix / _cfg.LAUNCHER.parent / _cfg.BIN_BACKUPS_DIR / backup_subdir / _cfg.LAUNCHER.name,
    )


def _find_launcher_archive(prefix: Path, backup_id: Optional[str]) -> Optional[Path]:
    for cand in _launcher_archive_candidates(prefix, backup_id):
        if _cfg.exists(cand):
            _cfg.safe_parent_chain(prefix, cand.parent)
            return cand
    return None


def _cleanup_empty_launcher_archive_dirs(prefix: Path, backup_id: Optional[str]) -> None:
    cands = _launcher_archive_candidates(prefix, backup_id)
    if not cands:
        return
    stop_dirs = (
        prefix / _cfg.BIN_BACKUPS_DIR,
        prefix / _cfg.LAUNCHER.parent / _cfg.BIN_BACKUPS_DIR,
    )
    for cand, stop_dir in zip(cands, stop_dirs):
        if _cfg.exists(stop_dir):
            with suppress(OSError, _cfg.InstallError):
                _cfg.safe_parent_chain(prefix, stop_dir)
                _cleanup_empty_dirs_up_to(cand.parent, stop_dir)


def _cleanup_archive_source_dirs_if_moved(prefix: Path, moved_from: Path) -> None:
    bin_backup_root = prefix / _cfg.LAUNCHER.parent / _cfg.BIN_BACKUPS_DIR
    prefix_backup_root = prefix / _cfg.BIN_BACKUPS_DIR
    for stop_dir in (prefix_backup_root, bin_backup_root):
        if moved_from.is_relative_to(stop_dir):
            with suppress(OSError, _cfg.InstallError):
                _cfg.safe_parent_chain(prefix, stop_dir)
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
        _cfg.safe_parent_chain(prefix, cand1.parent)
        created1: list[Path] = []
        try:
            for directory in (primary_root, cand1_sub, *_parent_dirs_between(cand1_sub, cand1.parent)):
                if not _cfg.exists(directory):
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
    _cfg.safe_parent_chain(fallback_root.parent, cand2.parent)
    created2: list[Path] = []
    try:
        for directory in (fallback_root, cand2_sub, *_parent_dirs_between(cand2_sub, cand2.parent)):
            if not _cfg.exists(directory):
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
        primary_root=prefix / _cfg.BIN_BACKUPS_DIR,
        fallback_root=prefix / _cfg.LAUNCHER.parent / _cfg.BIN_BACKUPS_DIR,
        subdir_name=f"{_cfg.BACKUP_PREFIX}{effective_id}",
        rel_under_archive=_cfg.LAUNCHER,
    )


def _archive_preserved_on_source_volume(
    prefix: Path,
    source: Path,
    rel_under_pending: Path,
    *,
    before_move=None,
) -> Path:
    for preserved_root in (prefix / _cfg.BIN_PRESERVED_DIR, prefix / _cfg.LAUNCHER.parent / _cfg.BIN_PRESERVED_DIR):
        if source.is_relative_to(preserved_root):
            _cfg.safe_parent_chain(preserved_root.parent, source.parent)
            if before_move is not None:
                before_move(source)
            return source
    bin_dir = prefix / _cfg.LAUNCHER.parent
    fallback_root = (
        bin_dir / _cfg.BIN_PRESERVED_DIR
        if source.is_relative_to(bin_dir)
        else source.parent / _cfg.BIN_PRESERVED_DIR
    )
    return _move_to_on_volume_archive(
        prefix,
        source,
        primary_root=prefix / _cfg.BIN_PRESERVED_DIR,
        fallback_root=fallback_root,
        subdir_name=f"{_cfg.PRESERVED_PREFIX}{uuid.uuid4().hex}",
        rel_under_archive=rel_under_pending,
        before_move=before_move,
    )
