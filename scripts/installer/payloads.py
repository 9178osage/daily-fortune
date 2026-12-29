"""Release payloads, layout checks, receipts, launchers, and journal parsing."""
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Optional
import uuid

from . import config as _cfg


def _legacy_package_re() -> re.Pattern[str]:
    return re.compile(re.escape((_cfg.APP / "daily_fortune").as_posix()) + r"/[A-Za-z_][A-Za-z_0-9]*\.py\Z")


def _has_flat_package(files: dict[str, str]) -> bool:
    return (_cfg.APP / "daily_fortune/__init__.py").as_posix() in files


def _release_main_re() -> re.Pattern[str]:
    return re.compile(re.escape((_cfg.APP / "releases").as_posix()) + r"/(?P<rid>v-[0-9a-f]{16})/main\.py\Z")


def _release_package_re() -> re.Pattern[str]:
    return re.compile(
        re.escape((_cfg.APP / "releases").as_posix())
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
        raise _cfg.InstallError("安装清单格式不受支持。")
    return next(iter(release_ids))


def _code_dir_relative(files: dict[str, str]) -> Path:
    rid = _release_id_for_files(files)
    return Path("daily_fortune") if rid is None else Path("releases") / rid


def _release_id(source_payloads: dict[str, bytes]) -> str:
    hasher = hashlib.sha256()
    for relative in sorted(source_payloads):
        hasher.update(relative.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(_cfg.digest(source_payloads[relative]).encode("ascii"))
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


def _source_payloads() -> dict[str, bytes]:
    source = Path(_cfg.SOURCE_FILE).resolve().parents[1]
    source_files = [(source / "main.py", Path("main.py"))]
    package = source / "daily_fortune"
    _cfg.safe_parent_chain(source, package)
    required = [source / "main.py", *(package / f"{name}.py" for name in _cfg.REQUIRED_MODULES)]
    missing = [path.relative_to(source).as_posix() for path in required if not _cfg.regular(path)]
    if missing:
        raise _cfg.InstallError("源码不完整或文件不是普通文件：{}".format("、".join(missing)))
    source_files.extend((p, Path("daily_fortune") / p.name) for p in sorted(package.glob("*.py")))
    package_re = re.compile(r"daily_fortune/[A-Za-z_][A-Za-z_0-9]*\.py\Z")
    payloads: dict[str, bytes] = {}
    for original, relative in source_files:
        rel_str = relative.as_posix()
        if not _cfg.regular(original) or (rel_str != "main.py" and not package_re.fullmatch(rel_str)):
            raise _cfg.InstallError("源码包含不支持的文件：{}".format(original))
        payloads[rel_str] = original.read_bytes()
    return payloads


def application_payloads():
    raw = _source_payloads()
    rid = _release_id(raw)
    release_root = _cfg.APP / "releases" / rid
    payloads: dict[str, bytes] = {
        (_cfg.APP / "main.py").as_posix(): _trampoline_bytes(),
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
    if _cfg.WINDOWS:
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
    app_main = shlex.quote(str(prefix / _cfg.APP / "main.py"))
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
        shlex.quote(str(prefix / _cfg.STATE)),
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
    config = next((c for c in (path.parent / "pyvenv.cfg", path.parent.parent / "pyvenv.cfg") if _cfg.regular(c)), None)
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
    candidate = sys.executable if _cfg.WINDOWS else os.environ.get("PYTHON") or sys.executable
    if not os.path.isabs(candidate):
        resolved = shutil.which(candidate)
        if not resolved:
            raise _cfg.InstallError("无法确定 Python 解释器绝对路径：{}".format(candidate))
        candidate = resolved
    return _base_interpreter(os.path.abspath(candidate))


def _print_install_complete(prefix: Path) -> None:
    print("安装完成：{}".format(prefix / _cfg.LAUNCHER))
    if _cfg.WINDOWS:
        print("运行：& {}".format(_cfg.powershell_quote(prefix / _cfg.LAUNCHER)))
        print("要在当前 PowerShell 中使用 daily-fortune 命令，执行：")
        print("  $env:Path = {} + ';' + $env:Path".format(_cfg.powershell_quote(prefix / "bin")))
        print("卸载：在源码目录执行 .\\uninstall.ps1 -Prefix {}（保留用户标识）。".format(_cfg.powershell_quote(prefix)))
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
    print("运行：{}".format(_cfg.COMMAND))
    print("卸载：在源码目录执行 sh uninstall.sh --prefix {}（保留用户标识）。".format(shlex.quote(str(prefix))))


def _remaining_archives(prefix: Path) -> list[Path]:
    """List backups and archives that uninstalling leaves in place."""
    bin_dir = prefix / _cfg.LAUNCHER.parent
    found = [
        directory
        for directory in (
            prefix / _cfg.BASE / _cfg.PRESERVED_DIR,
            *(parent / name for parent in (prefix, bin_dir) for name in (_cfg.BIN_BACKUPS_DIR, _cfg.BIN_PRESERVED_DIR)),
        )
        if _cfg.exists(directory) and any(directory.iterdir())
    ]
    parent = prefix / _cfg.BACKUPS if _cfg.WINDOWS else (prefix / _cfg.BASE).parent
    if _cfg.exists(parent):
        found.extend(
            entry for entry in sorted(parent.iterdir()) if entry.name.startswith((_cfg.BACKUP_PREFIX, _cfg.PRESERVED_PREFIX))
        )
    return found


def _print_uninstall_complete(prefix: Path) -> None:
    print("卸载完成。已保留用户数据：{}".format(prefix / _cfg.STATE))
    print("保留该目录可在重新安装后延续同一用户的每日结果；本工具不会自动删除它。")
    with suppress(OSError):
        remaining = _remaining_archives(prefix)
        if remaining:
            print("以下旧版备份和归档也未删除，确认不再需要后可手动删除：")
            for path in remaining:
                print("  {}".format(path))


def _expected_install_files(prefix: Path) -> dict[str, str]:
    payloads = application_payloads()
    expected = {relative: _cfg.digest(content) for relative, content in payloads.items()}
    expected[_cfg.LAUNCHER.as_posix()] = _cfg.digest(launcher_bytes(prefix))
    return expected


def _checked_receipt_object(receipt) -> dict[str, str]:
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"schema", "files"}
        or type(receipt["schema"]) is not int
    ):
        raise _cfg.InstallError("安装清单格式不受支持。")
    files = checked_hashes(receipt["files"])
    if receipt["schema"] != _receipt_schema(files):
        raise _cfg.InstallError("安装清单格式不受支持。")
    return files


def read_receipt(path):
    return _checked_receipt_object(_cfg.read_json(path, "安装清单"))


def checked_hashes(files) -> dict[str, str]:
    if not isinstance(files, dict):
        raise _cfg.InstallError("安装清单格式不受支持。")
    launcher_key = _cfg.LAUNCHER.as_posix()
    main_key = (_cfg.APP / "main.py").as_posix()
    if launcher_key not in files or main_key not in files:
        raise _cfg.InstallError("安装清单缺少必要文件。")
    legacy_pkg_re = _legacy_package_re()
    release_main_re = _release_main_re()
    release_pkg_re = _release_package_re()
    saw_legacy = False
    release_ids: set[str] = set()
    for relative, expected in files.items():
        if not isinstance(relative, str):
            raise _cfg.InstallError("安装清单路径越界或不受支持：{}".format(relative))
        if relative not in {launcher_key, main_key}:
            release_match = release_main_re.fullmatch(relative) or release_pkg_re.fullmatch(relative)
            if release_match is not None:
                release_ids.add(release_match.group("rid"))
            elif legacy_pkg_re.fullmatch(relative):
                saw_legacy = True
            else:
                raise _cfg.InstallError("安装清单路径越界或不受支持：{}".format(relative))
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise _cfg.InstallError("安装清单校验值损坏。")
    if saw_legacy and not _has_flat_package(files):
        raise _cfg.InstallError("安装清单缺少必要文件。")
    if len(release_ids) > 1:
        raise _cfg.InstallError("安装清单格式不受支持。")
    if release_ids:
        rid = next(iter(release_ids))
        versioned_required = {
            (_cfg.APP / "releases" / rid / "main.py").as_posix(),
            (_cfg.APP / "releases" / rid / "daily_fortune/__init__.py").as_posix(),
        }
        if not versioned_required.issubset(files):
            raise _cfg.InstallError("安装清单缺少必要文件。")
    elif (_cfg.APP / "daily_fortune/__init__.py").as_posix() not in files:
        raise _cfg.InstallError("安装清单缺少必要文件。")
    return files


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
        raise _cfg.InstallError("文件或目录具有只读或不可变标志，尚未卸载：{}".format(path))


def check_file(path, expected):
    if not _cfg.regular(path) or _cfg.digest(path.read_bytes()) != expected:
        raise _cfg._DamagedInstallation("文件已改动、缺失或为符号链接：{}".format(path))


def _name_list(names) -> str:
    listed = sorted(names)
    return "、".join(listed[:5]) + (" 等 {} 个".format(len(listed)) if len(listed) > 5 else "")


def check_application(app, files):
    rid = _release_id_for_files(files)
    allowed_dirs: set[Path] = set()
    if _has_flat_package(files):
        _cfg.safe_parent_chain(app.parent, app / "daily_fortune")
        allowed_dirs.add(app / "daily_fortune")
    if rid is not None:
        package = app / "releases" / rid / "daily_fortune"
        _cfg.safe_parent_chain(app.parent, package)
        allowed_dirs.update({app / "releases", app / "releases" / rid, package})
    actual: set[str] = set()
    for current, directories, names in os.walk(app, followlinks=False):
        for name in directories:
            path = Path(current) / name
            if path not in allowed_dirs:
                raise _cfg._DamagedInstallation("程序目录含未知目录或符号链接：{}".format(path))
        actual.update((Path(current) / name).relative_to(app).as_posix() for name in names)
    expected = {Path(relative).relative_to(_cfg.APP).as_posix(): value
                for relative, value in files.items() if relative != _cfg.LAUNCHER.as_posix()}
    if actual != expected.keys():
        problems = "；".join(
            "{}：{}".format(title, _name_list(names))
            for title, names in (("缺失", expected.keys() - actual), ("未知", actual - expected.keys()))
            if names
        )
        raise _cfg._DamagedInstallation("程序文件缺失或含未知文件（{}），请检查 {}。".format(problems, app))
    for relative, value in expected.items():
        check_file(app / relative, value)


def verify_command(command, env=None):
    try:
        result = subprocess.run(command, env=env, capture_output=True, encoding="utf-8", timeout=15)
    except (subprocess.TimeoutExpired, UnicodeError, OSError) as error:
        raise _cfg.InstallError("程序验证失败：{}".format(error)) from error
    if result.returncode or not result.stdout.strip():
        detail = result.stderr.strip() or "程序没有返回有效输出"
        raise _cfg.InstallError("程序验证失败：{}".format(detail))
    return result.stdout


def verify_application(app):
    command = [sys.executable, "-I", "-B", str(app / "main.py")]
    with tempfile.TemporaryDirectory(prefix="daily-fortune-verify-") as directory:
        env = dict(os.environ, DAILY_FORTUNE_HOME=directory, COLUMNS="76")
        version = verify_command([*command, "--version"], env)
        preview = verify_command([*command, "--date", "2026-11-08", "--plain"], env)
        if "符卡：" not in preview:
            raise _cfg.InstallError("程序验证失败：未生成预览短签。")
    return version


def _validate_journal_bin_path(raw: object, pending: Path) -> str:
    if not isinstance(raw, str):
        raise _cfg.InstallError("安装恢复记录格式不受支持：{}".format(pending))
    staged_path = Path(raw)
    if (
        staged_path.parent != _cfg.LAUNCHER.parent
        or not _cfg.STAGED_LAUNCHER_NAME.fullmatch(staged_path.name)
        or raw != (_cfg.LAUNCHER.parent / staged_path.name).as_posix()
    ):
        raise _cfg.InstallError("安装恢复记录中的启动器暂存路径无效：{}".format(raw))
    return raw


def _parse_journal(pending: Path) -> _cfg._Journal:
    journal_path = pending / _cfg.JOURNAL
    if _cfg.exists(journal_path):
        info = journal_path.lstat()
        if not stat.S_ISREG(info.st_mode) or _cfg.reparse_point(info):
            raise _cfg.InstallError("安装恢复记录不是普通文件：{}".format(journal_path))
    journal = _cfg.read_json(journal_path, "安装恢复记录")
    allowed_keys = {"schema", "old", "new", "staged_launcher", "backup_launcher", "backup_id"}
    if (
        not isinstance(journal, dict)
        or not ({"schema", "old", "new"} <= set(journal) <= allowed_keys)
        or type(journal["schema"]) is not int
        or journal["schema"] != 1
    ):
        raise _cfg.InstallError("安装恢复记录格式不受支持：{}".format(pending))
    old_files = None if journal["old"] is None else checked_hashes(journal["old"])
    new_files = None if journal["new"] is None else checked_hashes(journal["new"])
    if old_files is None and new_files is None:
        raise _cfg.InstallError("安装恢复记录格式不受支持：{}".format(pending))
    staged_launcher: Optional[str] = None
    if "staged_launcher" in journal:
        staged_launcher = _validate_journal_bin_path(journal["staged_launcher"], pending)
    backup_launcher: Optional[str] = None
    if "backup_launcher" in journal:
        if old_files is None or new_files is None:
            raise _cfg.InstallError("安装恢复记录格式不受支持：{}".format(pending))
        backup_launcher = _validate_journal_bin_path(journal["backup_launcher"], pending)
        if backup_launcher == staged_launcher:
            raise _cfg.InstallError("安装恢复记录中的启动器暂存路径冲突：{}".format(backup_launcher))
    backup_id: Optional[str] = None
    if "backup_id" in journal:
        if old_files is None or new_files is None:
            raise _cfg.InstallError("安装恢复记录格式不受支持：{}".format(pending))
        raw_backup_id = journal["backup_id"]
        if not isinstance(raw_backup_id, str) or _cfg.HEX32_NAME.fullmatch(raw_backup_id) is None:
            raise _cfg.InstallError("安装恢复记录中的备份编号无效：{}".format(pending))
        backup_id = raw_backup_id
    return _cfg._Journal(
        old_files=old_files,
        new_files=new_files,
        staged_launcher=staged_launcher,
        backup_launcher=backup_launcher,
        backup_id=backup_id,
    )


def _parse_bin_cleanup_record(path: Path) -> Optional[tuple[str, list[str]]]:
    if not _cfg.BIN_CLEANUP_NAME.fullmatch(path.name) or not _cfg.regular(path):
        return None
    try:
        data = _cfg.read_json(path, "暂存启动器清理记录")
    except (OSError, _cfg.InstallError, UnicodeError):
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
    if rel_obj.parent != _cfg.LAUNCHER.parent or _cfg.STAGED_LAUNCHER_NAME.fullmatch(rel_obj.name) is None:
        return None
    if not isinstance(hashes, list) or not hashes:
        return None
    if not all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item) for item in hashes):
        return None
    return rel_path, list(hashes)


def _write_bin_cleanup_record(prefix: Path, rel_path: str, matched_hash: str) -> Path:
    base = prefix / _cfg.BASE
    _cfg.safe_parent_chain(prefix, base)
    record_path = base / f"{_cfg.BIN_CLEANUP_PREFIX}{uuid.uuid4().hex}"
    payload = {"schema": 1, "path": rel_path, "hashes": [matched_hash]}
    _cfg.write_new(record_path, _cfg._encode_marker(payload), 0o600, sync=True)
    return record_path


def _matches_file_digest(path: Path, expected_hash: str) -> bool:
    try:
        return _cfg.regular(path) and _cfg.digest(path.read_bytes()) == expected_hash
    except OSError:
        return False


def _verified_slot_digest(path: Path, kind: str, files: dict[str, str]) -> Optional[str]:
    try:
        if not _cfg.regular(path):
            return None
        if kind == "receipt" and path.lstat().st_size > 1024 * 1024:
            return None
        raw = path.read_bytes()
        if kind == "receipt":
            if _checked_receipt_object(_cfg._load_json_bytes(raw, "安装清单")) != files:
                return None
            return _cfg.digest(raw)
        key = _cfg.LAUNCHER.as_posix() if kind == "launcher" else (_cfg.APP / "main.py").as_posix()
        file_digest = _cfg.digest(raw)
        return file_digest if file_digest == files[key] else None
    except (OSError, _cfg.InstallError, UnicodeError, ValueError):
        return None


def _matches_expected_slot_file(path: Path, kind: str, files: dict[str, str]) -> bool:
    return _verified_slot_digest(path, kind, files) is not None
