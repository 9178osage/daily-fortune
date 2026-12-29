"""Exercise the documented Windows PowerShell and cmd entry points."""

import os
import hashlib
import json
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import venv
from unittest.mock import patch
from zipfile import ZipFile

from daily_fortune import __version__
from scripts import manage_install

ROOT = Path(__file__).resolve().parents[1]
PREVIEW_ARGS = ("--date", "2026-11-08", "--plain")
WINDOWS_FIXTURE = ROOT / "tests/fixtures/daily-fortune-1.6.0-windows.zip"


@unittest.skipUnless(sys.platform == "win32", "requires Windows PowerShell and cmd")
class WindowsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fortune-win-test-")
        self.addCleanup(temporary.cleanup)
        self.external_directory = Path(temporary.name)
        self.local_data = self.external_directory / "中文 本地数据"
        self.local_data.mkdir()
        self.env = dict(
            os.environ,
            LOCALAPPDATA=str(self.local_data),
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
        )
        self.env.pop("DAILY_FORTUNE_HOME", None)
        self.installation = self.local_data / "daily-fortune"

    def manage(self, action, *args, source_directory=ROOT, expected_exit=0):
        process = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(source_directory / f"{action}.ps1"), *map(str, args)],
            cwd=self.external_directory,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(process.returncode, expected_exit, process.stdout + process.stderr)
        return process

    def interrupt_after_move(self, action, count):
        driver = """
import os
import sys
from scripts import manage_install

rename = manage_install.rename_exclusive
replace_with_backup = manage_install.replace_file_with_backup
remaining = int(sys.argv.pop(1))

def interrupt(source, target):
    global remaining
    rename(source, target)
    remaining -= 1
    if remaining == 0:
        os._exit(73)

def interrupt_backup(source, target, backup):
    global remaining
    replace_with_backup(source, target, backup)
    remaining -= 1
    if remaining == 0:
        os._exit(73)

manage_install.rename_exclusive = interrupt
manage_install.replace_file_with_backup = interrupt_backup
raise SystemExit(manage_install.main())
"""
        process = subprocess.run(
            [sys.executable, "-B", "-c", driver, str(count), action, "--prefix", str(self.installation)],
            cwd=ROOT, env=self.env, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=30,
        )
        self.assertEqual(process.returncode, 73, process.stdout + process.stderr)

    def run_launcher(self, *args, source=False, expected_exit=0):
        if source:
            setup = ""
            launcher = r"python .\main.py"
        else:
            setup = "$env:Path = $env:FORTUNE_TEST_BIN + ';' + $env:Path; "
            launcher = "daily-fortune"
        # The legacy PowerShell host uses this encoding to decode native stdout.
        arguments = " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
        command = (
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
            f"{setup}& {launcher} {arguments}; exit $LASTEXITCODE"
        )
        process = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", command],
            cwd=ROOT if source else self.external_directory,
            env=dict(self.env, FORTUNE_TEST_BIN=str(self.installation / "bin")),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(process.returncode, expected_exit, process.stdout + process.stderr)
        return process.stdout if expected_exit == 0 else process.stderr

    def previous_release(self):
        fixture = self.external_directory / "旧版 源码"
        with ZipFile(WINDOWS_FIXTURE) as archive:
            archive.extractall(fixture)
        # Python 3.14+ eagerly validates % formatting inside argparse help strings;
        # the frozen 1.6.0 installer only sets up the legacy tree, so escape its
        # unescaped %LOCALAPPDATA% help literal without changing what it installs.
        installer = fixture / "scripts" / "manage_install.py"
        script = installer.read_text(encoding="utf-8")
        patched = script.replace(
            'r"%LOCALAPPDATA%\\daily-fortune"',
            'r"%%LOCALAPPDATA%%\\daily-fortune"',
            1,
        )
        self.assertNotEqual(patched, script)
        installer.write_text(patched, encoding="utf-8")
        return fixture

    def test_default_install_update_and_reinstall(self):
        source_preview = self.run_launcher(*PREVIEW_ARGS, source=True)
        self.assertIn("符卡：", source_preview)
        self.assertNotIn("\x1b", source_preview)
        self.assertEqual(len(source_preview.splitlines()), 7)
        identity = self.installation / "state" / "user-id"
        original_identity = identity.read_bytes()

        self.manage("install", source_directory=self.previous_release())
        launcher = self.installation / "bin" / "daily-fortune.cmd"
        self.assertTrue(launcher.is_file())
        self.assertEqual("今日运势 1.6.0", self.run_launcher("--version").strip())
        self.assertIn("参数错误", self.run_launcher("--date", "2026-02-30", expected_exit=2))
        old_preview = self.run_launcher(*PREVIEW_ARGS)
        self.assertEqual(old_preview.splitlines()[1:5], source_preview.splitlines()[1:5])
        self.assertRegex(old_preview.splitlines()[6], r"^(?:[★☆]{7}|[1-7]/7)$")
        self.assertRegex(source_preview.splitlines()[6], r"^(?:[★☆]{7}|[1-7]/7)$")
        detailed = self.run_launcher("--full", *PREVIEW_ARGS)
        self.assertIn("赛博黄历", detailed)
        self.assertIn("今日寄语", detailed)
        self.assertIn("符卡：", self.run_launcher())
        self.assertIn("同日诸元未变", self.run_launcher(source=True))

        self.manage("update")
        self.assertIn(__version__, self.run_launcher("--version"))
        launcher_text = launcher.read_text(encoding="utf-8")
        self.assertIn(str(Path(sys.executable).absolute()), launcher_text)
        self.assertNotIn("sys.version_info", launcher_text)
        self.assertEqual(identity.read_bytes(), original_identity)
        self.assertEqual(self.run_launcher(*PREVIEW_ARGS), source_preview)
        self.assertIn("同日诸元未变", self.run_launcher())

        self.manage("uninstall")
        self.assertFalse(launcher.exists())
        self.assertFalse((self.installation / "app").exists())
        self.assertFalse((self.installation / "receipt.json").exists())
        self.assertEqual(identity.read_bytes(), original_identity)
        self.manage("install")
        self.assertIn("同日诸元未变", self.run_launcher())

    def test_replace_failure_restores_only_the_displaced_windows_file(self):
        for race in ("none", "new_target", "changed_backup"):
            with self.subTest(race=race):
                root = self.external_directory / race
                root.mkdir()
                source, target, backup = (root / name for name in ("staged", "live", "backup"))
                source.write_bytes(b"candidate")
                target.write_bytes(b"original")

                def fail_between_renames(dst, src, saved, flags, *unused):
                    self.assertEqual(flags, 0)
                    os.rename(dst, saved)
                    if race == "new_target":
                        target.write_bytes(b"concurrent")
                    if race == "changed_backup":
                        backup.rename(root / "original")
                        backup.write_bytes(b"unrelated")
                    return 0

                with (
                    patch.object(manage_install.ctypes, "WinDLL") as dll,
                    patch.object(manage_install.ctypes, "get_last_error", return_value=1177),
                    self.assertRaises(OSError) as error,
                ):
                    dll.return_value.ReplaceFileW.side_effect = fail_between_renames
                    manage_install.replace_file_with_backup(source, target, backup)
                self.assertEqual(getattr(error.exception, "winerror"), 1177)
                self.assertEqual(source.read_bytes(), b"candidate")
                if race == "none":
                    self.assertEqual(target.read_bytes(), b"original")
                    self.assertFalse(backup.exists())
                elif race == "new_target":
                    self.assertEqual(target.read_bytes(), b"concurrent")
                    self.assertEqual(backup.read_bytes(), b"original")
                else:
                    self.assertFalse(target.exists())
                    self.assertEqual((root / "original").read_bytes(), b"original")
                    self.assertEqual(backup.read_bytes(), b"unrelated")

    def test_flat_cli_can_finish_importing_after_update(self):
        self.manage("install", source_directory=self.previous_release())
        self.env["COLUMNS"] = "76"
        expected = self.run_launcher("--full", *PREVIEW_ARGS)
        self.assertIn("今日寄语", expected)
        # Stop the real 1.6.0 entry point between package imports. The updater
        # runs synchronously in another process, so no timing guesses are needed.
        driver = """
import runpy
import subprocess
import sys

update_script, entry = sys.argv[1:3]
sys.argv = sys.argv[2:]

class UpdateDuringImport:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "daily_fortune.draw_memory":
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", update_script],
                stdout=subprocess.DEVNULL, check=True, timeout=60,
            )
            print("update completed during legacy import", file=sys.stderr)

sys.meta_path.insert(0, UpdateDuringImport())
runpy.run_path(entry, run_name="__main__")
"""
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", driver, str(ROOT / "update.ps1"),
             str(self.installation / "app/main.py"), "--full", *PREVIEW_ARGS],
            cwd=self.external_directory,
            env=dict(self.env, DAILY_FORTUNE_HOME=str(self.installation / "state")),
            capture_output=True, encoding="utf-8", errors="replace", timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("update completed during legacy import", result.stderr)
        self.assertEqual(result.stdout, expected)
        self.assertIn(__version__, self.run_launcher("--version"))
        self.assertIn("太卜寄语", self.run_launcher("--full", *PREVIEW_ARGS))
        self.manage("uninstall")

    def interrupt_update_at_replacement(self, slot):
        driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install as m

prefix = m.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
stop = prefix / sys.argv.pop(1)
pending = prefix / m.TRANSACTION
recovering = pending.exists()
required = [prefix / m.LAUNCHER, prefix / m.APP / "main.py", prefix / m.RECEIPT]
legacy_module = prefix / m.APP / "daily_fortune/draw_memory.py"
if legacy_module.exists():
    required.append(legacy_module)

def watch(operation):
    def checked(source, target, *args):
        operation(source, target, *args)
        for path in required:
            if not path.is_file():
                raise AssertionError(f"missing {path} after {source} -> {target}")
        if recovering and Path(target) == pending:
            raise AssertionError("started another update without hitting recovery checkpoint")
        if Path(target) == stop and operation is replace_with_backup:
            os._exit(73)
    return checked

replace_with_backup = m.replace_file_with_backup
m.replace_file_with_backup = watch(replace_with_backup)
m.rename_exclusive = watch(m.rename_exclusive)
raise SystemExit(m.main())
"""
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", driver, str(slot), "update", "--prefix", str(self.installation)],
            cwd=ROOT, env=self.env, encoding="utf-8", errors="replace",
            capture_output=True, timeout=60,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        self.assertTrue((self.installation / manage_install.TRANSACTION).is_dir())
        self.assertIn(self.run_launcher("--version").strip(), ("今日运势 1.6.0", f"今日运势 {__version__}"))
        self.assertIn("赛博黄历", self.run_launcher("--full", *PREVIEW_ARGS))

    def test_update_recovers_after_process_termination(self):
        source_directory = self.previous_release()
        for slot in (manage_install.LAUNCHER, manage_install.RECEIPT):
            with self.subTest(slot=slot):
                self.manage("install", source_directory=source_directory)
                self.run_launcher("--plain")
                state = {path.name: path.read_bytes() for path in
                         (self.installation / "state").iterdir()}

                self.interrupt_update_at_replacement(slot)
                pending = self.installation / manage_install.TRANSACTION
                if slot == manage_install.RECEIPT:
                    legacy = Path("app/daily_fortune/__init__.py")
                    self.assertEqual(
                        (pending / legacy).read_bytes(),
                        (self.installation / legacy).read_bytes(),
                    )
                    self.interrupt_update_at_replacement(manage_install.APP / "main.py")
                    self.interrupt_update_at_replacement(manage_install.LAUNCHER)

                result = self.manage("update")
                self.assertIn("已恢复上次未完成", result.stdout)
                self.assertFalse(pending.exists())
                self.assertEqual(
                    {path.name: path.read_bytes() for path in
                     (self.installation / "state").iterdir()},
                    state,
                )
                self.assertIn(__version__, self.run_launcher("--version"))
                self.assertIn("同日诸元未变", self.run_launcher())
                self.manage("uninstall")

    def test_edited_dispatcher_can_run_restored_flat_release(self):
        self.manage("install", source_directory=self.previous_release())
        entry = self.installation / "app/main.py"
        original = entry.read_bytes()
        expected = self.run_launcher("--full", *PREVIEW_ARGS)
        self.interrupt_update_at_replacement(manage_install.RECEIPT)
        # A local edit keeps the new dispatcher in place when recovery
        # restores the flat receipt and removes the versioned code.
        edited = entry.read_bytes() + b"\n# local dispatcher comment\n"
        entry.write_bytes(edited)
        self.manage("update", expected_exit=1)
        self.assertEqual(entry.read_bytes(), edited)
        self.assertFalse((entry.parent / "releases").exists())
        self.assertEqual(self.run_launcher("--version").strip(), "今日运势 1.6.0")
        self.assertEqual(self.run_launcher("--full", *PREVIEW_ARGS), expected)
        entry.write_bytes(original)
        self.manage("uninstall")

    def test_launcher_only_rewrite_survives_publication_and_rollback_crashes(self):
        m = manage_install
        self.env["PYTHON"] = sys.executable
        self.manage("install")
        launcher = self.installation / m.LAUNCHER
        receipt = self.installation / m.RECEIPT
        expected = launcher.read_bytes()
        # Simulate a prior, valid managed launcher with unchanged release code.
        previous = expected + b"rem previous managed launcher\r\n"
        launcher.write_bytes(previous)
        files = m.read_receipt(receipt)
        files[m.LAUNCHER.as_posix()] = m.digest(previous)
        receipt.write_bytes(m.receipt_bytes(files))

        self.interrupt_update_at_replacement(m.LAUNCHER)
        self.assertEqual(launcher.read_bytes(), expected)
        self.interrupt_update_at_replacement(m.LAUNCHER)
        self.assertEqual(launcher.read_bytes(), previous)
        result = self.manage("update")
        self.assertIn("已恢复上次未完成", result.stdout)
        self.assertEqual(launcher.read_bytes(), expected)
        self.assertFalse((self.installation / m.TRANSACTION).exists())
        self.manage("uninstall")

    def test_uninstall_recovers_after_process_termination(self):
        self.manage("install")
        self.run_launcher("--plain")
        receipt = (self.installation / "receipt.json").read_bytes()

        self.interrupt_after_move("uninstall", 3)
        self.assertFalse((self.installation / "bin/daily-fortune.cmd").exists())
        self.assertEqual((self.installation / "receipt.json").read_bytes(), receipt)

        result = self.manage("update")
        self.assertIn("已恢复上次未完成", result.stdout)
        self.assertEqual((self.installation / "receipt.json").read_bytes(), receipt)
        self.assertIn("同日诸元未变", self.run_launcher())
        self.manage("uninstall")

    def test_initial_install_recovers_after_process_termination(self):
        for move in (2, 3):
            with self.subTest(move=move):
                self.interrupt_after_move("install", move)
                pending = self.installation / ".daily-fortune-transaction"
                self.assertTrue(pending.is_dir())

                result = self.manage("install")
                self.assertIn("已撤销上次未完成的首次安装", result.stdout)
                self.assertIn("安装完成", result.stdout)
                self.assertFalse(pending.exists())
                self.assertIn(__version__, self.run_launcher("--version"))
                self.manage("uninstall")

        self.interrupt_after_move("install", 2)
        uninstalled = self.manage("uninstall")
        self.assertIn("已撤销上次未完成的首次安装", uninstalled.stdout)
        self.assertIn("卸载完成", uninstalled.stdout)
        self.assertFalse((self.installation / "app").exists())

        self.interrupt_after_move("install", 2)
        updated = self.manage("update")
        self.assertIn("已撤销上次未完成的首次安装", updated.stdout)
        self.assertIn("安装完成", updated.stdout)
        self.assertIn(__version__, self.run_launcher("--version"))
        self.manage("uninstall")

    def test_staging_interruption_is_recovered_by_all_actions(self):
        driver = """
import os
import sys
from scripts import manage_install

def crash(_app):
    os._exit(73)

manage_install.verify_application = crash
raise SystemExit(manage_install.main())
"""
        for action, expected_marker in (
            ("install", "安装完成"),
            ("update", "安装完成"),
            ("uninstall", "卸载完成"),
        ):
            with self.subTest(action=action):
                self.installation = self.external_directory / f"win-staging-{action}"
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", driver, "install", "--prefix", str(self.installation)],
                    cwd=ROOT, env=self.env, text=True, encoding="utf-8", errors="replace",
                    capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                staging = self.installation / ".daily-fortune-staging"
                self.assertTrue(staging.is_dir())
                self.assertTrue((staging / "journal.json").is_file())

                recovered = self.manage(action, "-Prefix", self.installation)
                self.assertIn("已撤销上次未完成的首次安装", recovered.stdout)
                self.assertIn(expected_marker, recovered.stdout)
                self.assertFalse(staging.exists())
                self.assertEqual(list(self.installation.glob(".daily-fortune-cleanup-*")), [])
                self.assertEqual(list((self.installation / "bin").glob(".daily-fortune-launcher-*")), [])
                if action == "uninstall":
                    self.assertFalse((self.installation / "app").exists())
                else:
                    self.assertIn(__version__, self.run_launcher("--version"))
                    self.manage("uninstall", "-Prefix", self.installation)

    def test_interrupted_uninstall_cleanup_dir_does_not_block_reinstall(self):
        driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

rename = manage_install.rename_exclusive

def interrupt(source, target):
    rename(source, target)
    if Path(target).name.startswith(manage_install.CLEANUP_PREFIX):
        os._exit(73)

manage_install.rename_exclusive = interrupt
raise SystemExit(manage_install.main())
"""
        self.manage("install")
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", driver, "uninstall", "--prefix", str(self.installation)],
            cwd=ROOT, env=self.env, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        cleanup_dirs = list(self.installation.glob(".daily-fortune-cleanup-*"))
        self.assertEqual(len(cleanup_dirs), 1)
        self.assertTrue((self.installation / ".install.lock").is_file())
        self.assertFalse((self.installation / "app").exists())

        reinstalled = self.manage("install")
        self.assertIn("安装完成", reinstalled.stdout)
        self.assertEqual(list(self.installation.glob(".daily-fortune-cleanup-*")), [])
        self.assertIn(__version__, self.run_launcher("--version"))
        self.manage("uninstall")

    def test_recovery_preserves_unknown_files_in_transaction(self):
        self.manage("install", source_directory=self.previous_release())
        self.interrupt_after_move("update", 3)
        pending = self.installation / ".daily-fortune-transaction"
        note = pending / "debug-note.txt"
        note.write_text("preserve me", encoding="utf-8")
        app_note = pending / "app/daily_fortune/app-note.txt"
        app_note.parent.mkdir(parents=True, exist_ok=True)
        app_note.write_text("preserve app note", encoding="utf-8")

        result = self.manage("update")
        self.assertIn("已恢复上次未完成", result.stdout)
        self.assertIn("debug-note.txt", result.stderr)
        self.assertFalse(pending.exists())
        (preserved,) = (self.installation / "backups").glob("daily-fortune-preserved-*")
        self.assertEqual((preserved / "debug-note.txt").read_text(encoding="utf-8"), "preserve me")
        self.assertEqual(
            (preserved / ".preserved-from-app/daily_fortune/app-note.txt").read_text(encoding="utf-8"),
            "preserve app note",
        )
        self.assertIn(__version__, self.run_launcher("--version"))
        self.manage("uninstall")

    def test_custom_prefix_uses_its_own_state(self):
        self.installation = self.external_directory / "自定义 安装"
        self.manage("install", "-Prefix", str(self.installation) + "\\")
        self.assertIn("符卡：", self.run_launcher(*PREVIEW_ARGS))
        self.assertTrue((self.installation / "state" / "user-id").is_file())
        self.assertFalse((self.local_data / "daily-fortune").exists())
        self.manage("uninstall", "-Prefix", self.installation)

    def test_launcher_restores_console_codepage(self):
        probe = subprocess.run(
            ["cmd.exe", "/d", "/c", "chcp"], capture_output=True, text=True
        )
        if probe.returncode:
            self.skipTest("此 runner 没有可切换的 Windows 控制台代码页")
        self.manage("install")
        script = self.external_directory / "check-codepage.cmd"
        script.write_text(
            "\n".join((
                "@echo off",
                "setlocal EnableDelayedExpansion",
                'for /f "tokens=2 delims=:" %%A in (\'chcp 2^>nul\') do set "ORIGINAL=%%A"',
                'set "ORIGINAL=%ORIGINAL: =%"',
                "chcp 437 >nul",
                'call "%FORTUNE_TEST_LAUNCHER%" --version >nul',
                "set \"RESULT=%errorlevel%\"",
                'for /f "tokens=2 delims=:" %%A in (\'chcp 2^>nul\') do set "AFTER=%%A"',
                'set "AFTER=%AFTER: =%"',
                "chcp %ORIGINAL% >nul",
                "echo %AFTER%",
                "exit /b %RESULT%",
            )) + "\n",
            encoding="ascii",
        )
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", str(script)],
            env=dict(
                self.env,
                FORTUNE_TEST_LAUNCHER=str(
                    self.installation / "bin/daily-fortune.cmd"
                ),
            ),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "437")
        self.manage("uninstall")

    def test_failed_install_leaves_no_prefix_or_lock(self):
        source = self.external_directory / "缺失源码"
        shutil.copytree(ROOT / "daily_fortune", source / "daily_fortune",
                        ignore=shutil.ignore_patterns("cli.py", "__pycache__"))
        shutil.copy2(ROOT / "main.py", source / "main.py")
        manager = source / "scripts"
        manager.mkdir()
        shutil.copy2(ROOT / "scripts/manage_install.py", manager / "manage_install.py")
        shutil.copy2(ROOT / "scripts/__init__.py", manager / "__init__.py")
        shutil.copytree(
            ROOT / "scripts/installer",
            manager / "installer",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copy2(ROOT / "scripts/manage_install.ps1", manager / "manage_install.ps1")
        shutil.copy2(ROOT / "install.ps1", source / "install.ps1")
        self.manage("install", source_directory=source, expected_exit=1)
        self.assertFalse(self.installation.exists())

    def test_modified_program_refuses_uninstall(self):
        self.manage("install")
        main = self.installation / "app/main.py"
        main.write_bytes(main.read_bytes() + b"\n# modified\n")
        self.manage("uninstall", expected_exit=1)
        self.assertTrue(main.exists())

    def test_manifest_path_traversal_and_corruption_are_rejected(self):
        self.manage("install")
        outside = self.installation.parent / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        receipt_path = self.installation / "receipt.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        receipt["files"]["../outside.txt"] = hashlib.sha256(outside.read_bytes()).hexdigest()
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        self.manage("uninstall", expected_exit=1)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

        receipt_path.write_text("{", encoding="utf-8")
        self.manage("update", expected_exit=1)
        self.assertTrue(receipt_path.exists())

    def test_repair_replaces_missing_program_files_and_keeps_draw_history(self):
        self.manage("install")
        self.run_launcher("--plain")
        (module,) = self.installation.glob("app/releases/*/daily_fortune/render.py")
        module.unlink()
        self.assertIn("update.ps1 -Repair", self.manage("update", expected_exit=1).stderr)
        self.manage("update", "-Repair")
        self.assertIn("同日诸元未变", self.run_launcher("--plain"))
        self.assertEqual(len(list(self.installation.glob("backups/daily-fortune-preserved-*/app/main.py"))), 1)
        self.manage("uninstall")

    def test_unknown_file_and_directory_survive_uninstall_refusal(self):
        self.manage("install")
        unknown_file = self.installation / "app/personal.txt"
        unknown_dir = self.installation / "app/extra"
        unknown_file.write_text("keep", encoding="utf-8")
        unknown_dir.mkdir()
        self.manage("uninstall", expected_exit=1)
        self.assertEqual(unknown_file.read_text(encoding="utf-8"), "keep")
        self.assertTrue(unknown_dir.is_dir())

    def test_junction_inside_installation_is_rejected(self):
        self.manage("install")
        outside = self.external_directory / "outside"
        outside.mkdir()
        junction = self.installation / "app/junction"
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if result.returncode:
            self.skipTest(result.stderr or result.stdout)
        self.manage("uninstall", expected_exit=1)
        self.assertTrue(junction.exists())
        subprocess.run(["cmd.exe", "/d", "/c", "rmdir", str(junction)], check=True)

    def test_powershell_installer_searches_all_python_candidates(self):
        script = (ROOT / "scripts/manage_install.ps1").read_text(encoding="utf-8")
        self.assertIn("Get-Command $name -CommandType Application -All", script)
        self.assertNotIn("Select-Object -First 1", script)

    def test_console_mode_restore_failure_is_reported(self):
        from daily_fortune import _windows

        class Stream:
            @staticmethod
            def fileno():
                return 1

        with patch.object(_windows.msvcrt, "get_osfhandle", return_value=10), \
                patch.object(_windows, "_get_console_mode", return_value=True), \
                patch.object(_windows, "_set_console_mode", side_effect=(True, False)):
            with self.assertRaises(OSError):
                with _windows.virtual_terminal(Stream()):
                    pass

    def test_conflict_delivery_replays_across_all_three_entrypoints(self):
        retire_driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[1])
old_files = manage_install.read_receipt(prefix / manage_install.RECEIPT)
launcher = prefix / manage_install.LAUNCHER
original = launcher.read_bytes()
new_files = dict(old_files)
new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(b"rem new launcher\\r\\n")

pending = prefix / manage_install.TRANSACTION
internal = pending / ".preserved-concurrent-edit" / manage_install.LAUNCHER
internal.parent.mkdir(parents=True)
internal.write_bytes(original + b"rem archived edit\\r\\n")
reference = (
    prefix
    / "bin"
    / manage_install.BIN_PRESERVED_DIR
    / f"{manage_install.PRESERVED_PREFIX}{'a' * 32}"
    / manage_install.LAUNCHER.name
)
reference.parent.mkdir(parents=True)
reference.write_bytes(original)
(pending / manage_install.JOURNAL).write_bytes(
    manage_install.json.dumps(
        {"schema": 1, "old": old_files, "new": new_files, "backup_id": "c" * 32}
    ).encode("utf-8")
)
launcher.write_bytes(original + b"rem live edit\\r\\n")

orig_rename = manage_install.rename_exclusive

def stop_after_retire_move(source, target):
    orig_rename(source, target)
    if Path(source) == pending:
        os._exit(73)

manage_install.rename_exclusive = stop_after_retire_move
manage_install._raise_recovered_concurrent_abort(
    prefix,
    pending,
    journal=manage_install._Journal(old_files=old_files, new_files=new_files, backup_id="c" * 32),
    old_files=old_files,
    new_files=new_files,
    concurrent_modified={launcher},
    external_preserved=(reference,),
)
"""
        for action in ("install", "update", "uninstall"):
            with self.subTest(action=action):
                prefix = manage_install.prefix_path(self.external_directory / f"win-conflict-{action}")
                self.manage("install", "-Prefix", prefix)
                launcher = prefix / "bin/daily-fortune.cmd"
                original = launcher.read_bytes()
                live_edit = original + b"rem live edit\r\n"
                archived_edit = original + b"rem archived edit\r\n"
                reference = (
                    prefix
                    / "bin"
                    / manage_install.BIN_PRESERVED_DIR
                    / f"{manage_install.PRESERVED_PREFIX}{'a' * 32}"
                    / manage_install.LAUNCHER.name
                )
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", retire_driver, str(prefix)],
                    cwd=ROOT,
                    env=self.env,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                (retained,) = (prefix / manage_install.BACKUPS).glob(
                    f"{manage_install.PRESERVED_PREFIX}*"
                )
                expected_archived = retained / ".preserved-concurrent-edit" / manage_install.LAUNCHER

                result = self.manage(action, "-Prefix", prefix, expected_exit=1)
                self.assertIn(f"本轮冲突的现行受管文件编辑位于：{launcher}", result.stderr)
                self.assertIn(f"本轮冲突的归档编辑已保留至：{expected_archived}", result.stderr)
                self.assertIn(
                    f"本轮冲突对应的原始清单参考副本（未被修改）已保留至：{reference}",
                    result.stderr,
                )
                self.assertNotIn("另一份编辑", result.stderr)
                delivery_root = prefix / manage_install.PRESERVED_DIR
                self.assertFalse(
                    (delivery_root / manage_install.CONFLICT_DELIVERY_PENDING_RECORD).exists()
                )
                self.assertFalse(
                    (delivery_root / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD).exists()
                )
                self.assertEqual(launcher.read_bytes(), live_edit)
                self.assertEqual(expected_archived.read_bytes(), archived_edit)
                self.assertEqual(reference.read_bytes(), original)

        with self.subTest(case="corrupt pending conflict record and invalid role do not crash"):
            corrupt_prefix = manage_install.prefix_path(self.external_directory / "win-conflict-corrupt")
            self.manage("install", "-Prefix", corrupt_prefix)
            delivery_root = corrupt_prefix / manage_install.PRESERVED_DIR
            delivery_root.mkdir(exist_ok=True)
            corrupt_record = delivery_root / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
            corrupt_record.write_text("{", encoding="utf-8")
            refused = self.manage("install", "-Prefix", corrupt_prefix, expected_exit=1)
            self.assertIn("拒绝覆盖", refused.stderr)
            self.assertEqual(corrupt_record.read_text(encoding="utf-8"), "{")

            bad_roles: tuple[object, ...] = ([], {})
            for bad_role in bad_roles:
                corrupt_record.write_text(
                    json.dumps(
                        {
                            "schema": 2,
                            "entries": [
                                {
                                    "path": str(corrupt_prefix / "bin/daily-fortune.cmd"),
                                    "relative": None,
                                    "hash": "a" * 64,
                                    "transaction_id": "d" * 32,
                                    "retained_root": None,
                                    "role": bad_role,
                                    "slot": "bin/daily-fortune.cmd",
                                    "original_hash": "b" * 64,
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                for action in ("install", "update", "uninstall"):
                    res = self.manage(action, "-Prefix", corrupt_prefix, expected_exit=1)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertNotIn("TypeError", res.stderr)

    def test_live_receipt_canonical_equivalence_and_legacy_archive_across_entrypoints(self):
        m = manage_install
        self.manage("install")
        self.assertIn(__version__, self.run_launcher("--version"))
        prefix = m.prefix_path(self.installation)
        launcher = prefix / m.LAUNCHER
        # Keep all three operations in the refusal path after replay.
        edited = launcher.read_bytes() + b"rem independent edit\r\n"
        launcher.write_bytes(edited)
        receipt = prefix / m.RECEIPT
        files = m.read_receipt(receipt)
        canonical = m.receipt_bytes(files)
        canonical_digest = m.digest(canonical)
        compact = json.dumps(
            {"schema": 1, "files": files},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        reordered = (
            json.dumps(
                {"files": dict(reversed(list(files.items()))), "schema": 1},
                indent=4,
                ensure_ascii=True,
            )
            .replace("\n", "\r\n")
            .encode("utf-8")
            + b"\r\n"
        )
        changed = json.dumps(
            {"schema": 1, "files": {**files, m.LAUNCHER.as_posix(): "f" * 64}},
            ensure_ascii=False,
        ).encode("utf-8")
        pending = prefix / m.PRESERVED_DIR / m.CONFLICT_DELIVERY_PENDING_RECORD
        reported = prefix / m.PRESERVED_DIR / m.CONFLICT_DELIVERY_REPORTED_RECORD
        actions = ("install", "update", "uninstall")

        def stage(entry: dict[str, object]) -> None:
            m._write_conflict_delivery_entries(
                prefix,
                m.CONFLICT_DELIVERY_PENDING_RECORD,
                m.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                [entry],
                "冲突待提示记录",
            )

        def replay(action: str) -> str:
            err = self.manage(action, expected_exit=1).stderr
            self.assertNotIn("Traceback", err)
            self.assertEqual(launcher.read_bytes(), edited)
            return err

        receipt_cases = (
            ("compact", compact, True),
            ("reordered", reordered, True),
            ("changed", changed, False),
            ("truncated", compact[:-6], False),
        )
        for action in actions:
            for variant, raw, valid in receipt_cases:
                with self.subTest(case="live_receipt", action=action, variant=variant):
                    stage(
                        {
                            "transaction_id": "e" * 32,
                            "retained_root": None,
                            "path": str(receipt),
                            "relative": None,
                            "hash": canonical_digest,
                            "role": "current_reference",
                            "slot": m.RECEIPT.as_posix(),
                            "original_hash": canonical_digest,
                        }
                    )
                    receipt.write_bytes(raw)
                    result = replay(action)
                    self.assertEqual(receipt.read_bytes(), raw)
                    self.assertEqual(pending.exists(), not valid)
                    if not valid:
                        self.assertIn("内容较登记时已变化", result)
                        self.assertNotIn("内容与原清单一致", result)
                        receipt.write_bytes(canonical)
                        result = replay(action)
                    self.assertIn("内容与原清单一致", result)
                    self.assertNotIn("内容较登记时已变化", result)
                    self.assertFalse(pending.exists())
                    self.assertFalse(reported.exists())

        relative = ".preserved-concurrent-edit/bin/daily-fortune.cmd"
        candidate = prefix / m.BACKUPS / (m.PRESERVED_PREFIX + "1" * 32) / relative
        candidate.parent.mkdir(parents=True)
        stage(
            {
                "path": str(prefix / m.TRANSACTION / relative),
                "relative": relative,
                "hash": m.digest(b"current"),
            }
        )
        for index, action in enumerate(actions):
            with self.subTest(case="legacy_archive_mismatch", action=action):
                payload = f"older copy {index}".encode("utf-8")
                candidate.write_bytes(payload)
                first = replay(action)
                self.assertIn("发现旧格式候选，内容与登记摘要不符，无法确认所属轮次", first)
                self.assertIn(str(candidate), first)
                self.assertNotIn("本轮", first)
                self.assertNotIn("内容较登记时已变化", first)
                repeat = replay(actions[(index + 1) % 3])
                self.assertNotIn(str(candidate), repeat)
                self.assertNotIn("发现旧格式候选", repeat)
                self.assertTrue(pending.exists())
                self.assertEqual(candidate.read_bytes(), payload)

    def test_entrypoints_work_when_site_packages_has_scripts_package(self):
        venv_dir = self.external_directory / "shadow-venv"
        venv.EnvBuilder(with_pip=False).create(venv_dir)
        venv_python = venv_dir / "Scripts" / "python.exe"
        purelib = Path(
            subprocess.check_output(
                [str(venv_python), "-I", "-B", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                text=True,
                encoding="utf-8",
                timeout=30,
            ).strip()
        )
        shadow_scripts = purelib / "scripts"
        shadow_scripts.mkdir(parents=True, exist_ok=True)
        (shadow_scripts / "__init__.py").write_text("SHADOW = True\n", encoding="utf-8")
        shadow_probe = subprocess.run(
            [str(venv_python), "-I", "-B", "-c", "import scripts; print(scripts.__file__)"],
            cwd=self.external_directory,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(shadow_probe.returncode, 0, shadow_probe.stdout + shadow_probe.stderr)
        self.assertEqual(Path(shadow_probe.stdout.strip()).resolve(), (shadow_scripts / "__init__.py").resolve())

        shadowed_env = dict(
            self.env,
            PATH=str(venv_python.parent) + os.pathsep + self.env["PATH"],
        )
        for action in ("install", "update", "uninstall"):
            process = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(ROOT / f"{action}.ps1"),
                ],
                cwd=self.external_directory,
                env=shadowed_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            if action == "install":
                self.assertIn(__version__, self.run_launcher("--version"))
