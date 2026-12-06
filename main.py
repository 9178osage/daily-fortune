#!/usr/bin/env python3
"""Entry point, including isolated (-I) installed launchers."""

from importlib.abc import InspectLoader, MetaPathFinder
from importlib.machinery import ModuleSpec
import os
from pathlib import Path
import stat
import sys
from types import CodeType, ModuleType
from typing import Optional, Sequence

if sys.version_info < (3, 11):
    raise SystemExit("今日运势需要 Python 3.11 或更新版本。")

sys.dont_write_bytecode = True


class _SnapshotLoader(InspectLoader):
    def __init__(self, sources: dict[str, tuple[str, Optional[bytes], Optional[OSError]]]) -> None:
        self._sources = sources

    def get_filename(self, fullname: str) -> str:
        if fullname not in self._sources:
            raise ImportError(f"missing snapshot source for {fullname}", name=fullname)
        return self._sources[fullname][0]

    def is_package(self, fullname: str) -> bool:
        return fullname == "daily_fortune"

    def get_source(self, fullname: str) -> Optional[str]:
        entry = self._sources.get(fullname)
        if entry is None:
            return None
        _, data, error = entry
        if error is not None:
            raise error
        if data is None:
            return None
        return data.decode("utf-8")

    def get_code(self, fullname: str) -> Optional[CodeType]:
        entry = self._sources.get(fullname)
        if entry is None:
            return None
        origin, data, error = entry
        if error is not None:
            raise error
        if data is None:
            return None
        return compile(data, origin, "exec", dont_inherit=True)

    def exec_module(self, module: ModuleType) -> None:
        code = self.get_code(module.__name__)
        if code is None:
            raise ImportError(
                f"cannot load snapshot module {module.__name__}",
                name=module.__name__,
            )
        exec(code, module.__dict__)


class _SnapshotFinder(MetaPathFinder):
    def __init__(
        self,
        loader: _SnapshotLoader,
        sources: dict[str, tuple[str, Optional[bytes], Optional[OSError]]],
    ) -> None:
        self._loader = loader
        self._sources = sources

    def find_spec(
        self,
        fullname: str,
        path: Optional[Sequence[str]] = None,
        target: Optional[ModuleType] = None,
    ) -> Optional[ModuleSpec]:
        if fullname != "daily_fortune" and not fullname.startswith("daily_fortune."):
            return None
        entry = self._sources.get(fullname)
        if entry is None:
            return None
        spec = ModuleSpec(
            fullname,
            self._loader,
            origin=entry[0],
            is_package=(fullname == "daily_fortune"),
        )
        spec.has_location = True
        return spec


def _snapshot_package(app_dir: Path) -> dict[str, tuple[str, Optional[bytes], Optional[OSError]]]:
    package_dir = app_dir / "daily_fortune"
    sources: dict[str, tuple[str, Optional[bytes], Optional[OSError]]] = {}
    if sys.platform != "win32":
        dir_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        pkg_fd = os.open(package_dir, dir_flags)
        try:
            for name in sorted(os.listdir(pkg_fd)):
                if not name.endswith(".py"):
                    continue
                stem = name[:-3]
                if not stem.isidentifier():
                    continue
                module_name = (
                    "daily_fortune" if stem == "__init__" else f"daily_fortune.{stem}"
                )
                origin = str(package_dir / name)
                try:
                    file_fd = os.open(name, file_flags, dir_fd=pkg_fd)
                    try:
                        info = os.fstat(file_fd)
                        if not stat.S_ISREG(info.st_mode):
                            os.close(file_fd)
                            continue
                    except BaseException:
                        os.close(file_fd)
                        raise
                    with os.fdopen(file_fd, "rb") as stream:
                        data = stream.read()
                except OSError as error:
                    if stem == "__init__":
                        raise
                    sources[module_name] = (origin, None, error)
                    continue
                sources[module_name] = (origin, data, None)
        finally:
            os.close(pkg_fd)
    else:
        if not package_dir.is_dir():
            raise FileNotFoundError(str(package_dir))
        for entry in sorted(package_dir.iterdir(), key=lambda item: item.name):
            if entry.suffix != ".py" or not entry.stem.isidentifier():
                continue
            module_name = (
                "daily_fortune"
                if entry.stem == "__init__"
                else f"daily_fortune.{entry.stem}"
            )
            try:
                info = entry.lstat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                data = entry.read_bytes()
            except OSError as error:
                if entry.stem == "__init__":
                    raise
                sources[module_name] = (str(entry), None, error)
                continue
            sources[module_name] = (str(entry), data, None)
    if "daily_fortune" not in sources:
        raise FileNotFoundError(str(package_dir / "__init__.py"))
    return sources


def _install_package_snapshot(app_dir: Path) -> None:
    if "daily_fortune" in sys.modules:
        return
    sources = _snapshot_package(app_dir)
    loader = _SnapshotLoader(sources)
    sys.meta_path.insert(0, _SnapshotFinder(loader, sources))


_install_package_snapshot(Path(__file__).resolve().parent)

# The installed launcher uses -I and an in-memory snapshot of daily_fortune.
from daily_fortune.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
