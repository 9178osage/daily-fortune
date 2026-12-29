"""Install/uninstall integration tests; every destination lives in TemporaryDirectory."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Optional
import unittest
import venv
from unittest.mock import patch
from zipfile import ZipFile

from daily_fortune import __version__
from scripts import manage_install

ROOT = Path(__file__).resolve().parents[1]
MANAGER = ROOT / "scripts/manage_install.py"
MACOS_FIXTURE = ROOT / "tests/fixtures/daily-fortune-1.5.0-macos.zip"
NEXT_VERSION = "99.0.0"
CURRENT = f"今日运势 {__version__}"
NEXT = f"今日运势 {NEXT_VERSION}"


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="fortune-install-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.prefix = self.root / "中文安装 有 空格 ' 引号"
        self.env = dict(os.environ, PATH="/usr/bin:/bin", PYTHON=sys.executable)
        self.env.pop("DAILY_FORTUNE_HOME", None)

    def manage(self, action, *options, success=True, env=None, manager=MANAGER):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(manager), action, *options, "--prefix", str(self.prefix)],
            text=True, capture_output=True, env=env or self.env, timeout=30,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        return result

    @property
    def launcher(self):
        return self.prefix / "bin/今日运势"

    @property
    def base(self):
        return self.prefix / "share/daily-fortune"

    def run_installed(self, *arguments):
        result = subprocess.run([str(self.launcher), *arguments], capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def install_previous_release(self):
        old_release = self.root / "old-release"
        with ZipFile(MACOS_FIXTURE) as archive:
            archive.extractall(old_release)
        self.manage("install", manager=old_release / "scripts/manage_install.py")
        return old_release

    def interrupt_after_move(self, action, count):
        driver = """
import os
import sys
from scripts import manage_install

rename = manage_install.rename_exclusive
remaining = int(sys.argv.pop(1))

def interrupt(source, target):
    global remaining
    rename(source, target)
    remaining -= 1
    if remaining == 0:
        os._exit(73)

manage_install.rename_exclusive = interrupt
raise SystemExit(manage_install.main())
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", driver, str(count), action, "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 73, result.stdout + result.stderr)

    def test_install_run_uninstall_and_reinstall_preserves_identity(self):
        installed = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--prefix", str(self.prefix)],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertTrue(os.access(self.launcher, os.X_OK))
        output = self.run_installed("--date", "2026-11-08", "--plain")
        self.assertIn("穷观阵推演已毕", output)
        self.assertIn("符卡：", output)
        self.assertIn("2026-11-08", self.run_installed("--full", "--date", "2026-11-08"))
        self.assertEqual(output, self.run_installed("--date", "2026-11-08", "--plain"))
        state = self.base / "state/user-id"
        identity = state.read_bytes()
        self.assertIn("符卡：", self.run_installed())
        self.assertIn("同日诸元未变", self.run_installed())
        # Uninstall must leave the anonymous identity and draw history untouched.
        uninstalled = subprocess.run(
            ["/bin/sh", str(ROOT / "uninstall.sh"), "--prefix", str(self.prefix)],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(uninstalled.returncode, 0, uninstalled.stderr)
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.base / "app").exists())
        self.assertFalse((self.base / "receipt.json").exists())
        self.assertEqual(state.read_bytes(), identity)
        self.manage("install")
        self.assertIn("同日诸元未变", self.run_installed())
        self.assertEqual(output, self.run_installed("--date", "2026-11-08", "--plain"))
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_preserves_launcher_and_state_and_keeps_old_program(self):
        old_release = self.install_previous_release()
        old_package = old_release / "daily_fortune/__init__.py"
        self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
        self.run_installed("--date", "2026-11-08", "--plain")
        state = self.base / "state"
        marker = state / "drawn-2026-11-08"
        marker.write_bytes(b"1")
        old_identity = (state / "user-id").read_bytes()
        old_launcher = (self.launcher.stat().st_ino, self.launcher.read_bytes())
        old_receipt = (self.base / "receipt.json").read_bytes()

        result = subprocess.run(
            ["/bin/sh", str(ROOT / "update.sh"), "--prefix", str(self.prefix)],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("更新完成", result.stdout)
        expected = subprocess.check_output(
            [sys.executable, "-I", "-B", str(ROOT / "main.py"), "--version"], env=self.env, text=True,
        )
        self.assertNotEqual(expected.strip(), "今日运势 1.5.0")
        self.assertEqual(self.run_installed("--version"), expected)
        self.assertNotEqual((self.launcher.stat().st_ino, self.launcher.read_bytes()), old_launcher)
        self.assertEqual((state / "user-id").read_bytes(), old_identity)
        self.assertEqual(marker.read_bytes(), b"1")
        (backup,) = self.base.parent.glob("daily-fortune-backup-*")
        self.assertEqual((backup / "receipt.json").read_bytes(), old_receipt)
        self.assertEqual((backup / "app/daily_fortune/__init__.py").read_bytes(), old_package.read_bytes())
        self.assertEqual((backup / "bin/今日运势").read_bytes(), old_launcher[1])
        self.manage("update")  # A retry with identical content keeps just one backup.
        self.assertEqual(list(self.base.parent.glob("daily-fortune-backup-*")), [backup])
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_restores_old_program_if_switch_fails(self):
        for fail_stage in ("retire_old_code", "publish_receipt", "archive_backup"):
            with self.subTest(fail_stage=fail_stage):
                self.prefix = self.root / f"switch-fails-{fail_stage}"
                self.manage("install")
                payloads = manage_install._source_payloads()
                payloads["daily_fortune/__init__.py"] += b"\n# Different staged source\n"
                old_receipt = (self.base / "receipt.json").read_bytes()
                rename = manage_install.rename_exclusive
                swap = manage_install.rename_swap
                orig_retire = manage_install.retire_change

                def fail_retire_old_code(source, target):
                    if source.parent == self.base / "app/releases" and target.is_relative_to(self.base / manage_install.TRANSACTION / "app"):
                        raise OSError("测试更新中断")
                    rename(source, target)

                def fail_publishing_receipt_swap(source, target):
                    if source.parent.name == "new" and target == self.base / "receipt.json":
                        raise OSError("测试更新中断")
                    swap(source, target)

                def fail_archiving_backup(*args, **kwargs):
                    if kwargs.get("keep_backup"):
                        raise OSError("测试归档备份中断")
                    return orig_retire(*args, **kwargs)

                if fail_stage == "publish_receipt":
                    with patch.object(manage_install, "_source_payloads", return_value=payloads), \
                            patch.object(manage_install, "rename_swap", side_effect=fail_publishing_receipt_swap), \
                            self.assertRaisesRegex(manage_install.InstallError, "已恢复原版本"):
                        manage_install.update(self.prefix)
                else:
                    target_name = "rename_exclusive" if fail_stage == "retire_old_code" else "retire_change"
                    hook = fail_retire_old_code if fail_stage == "retire_old_code" else fail_archiving_backup
                    with patch.object(manage_install, "_source_payloads", return_value=payloads), \
                            patch.object(manage_install, target_name, side_effect=hook), \
                            self.assertRaisesRegex(manage_install.InstallError, "已恢复原版本"):
                        manage_install.update(self.prefix)
                self.assertEqual((self.base / "receipt.json").read_bytes(), old_receipt)
                self.assertIn("今日运势", self.run_installed("--version"))
                self.assertEqual(list(self.base.parent.glob("daily-fortune-backup-*")), [])
                self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_old_backups_are_pruned_unless_the_user_changed_them(self):
        self.manage("install")
        payloads = manage_install._source_payloads()
        original = payloads["daily_fortune/__init__.py"]
        created: list[Path] = []
        for number in range(manage_install.BACKUPS_KEPT + 2):
            payloads["daily_fortune/__init__.py"] = original + f"\n# build {number}\n".encode()
            with patch.dict(os.environ, self.env), \
                    patch.object(manage_install, "_source_payloads", return_value=payloads), \
                    redirect_stdout(io.StringIO()):
                manage_install.update(manage_install.prefix_path(self.prefix))
            (backup,) = set(self.base.parent.glob("daily-fortune-backup-*")) - set(created)
            created.append(backup)
            if number == 0:
                (backup / "my-note.txt").write_text("keep", encoding="utf-8")
        self.assertEqual(
            sorted(self.base.parent.glob("daily-fortune-backup-*")),
            sorted([created[0], *created[-manage_install.BACKUPS_KEPT:]]),
        )
        self.assertEqual((created[0] / "my-note.txt").read_text(encoding="utf-8"), "keep")
        self.assertIn("今日运势", self.run_installed("--version"))
        report = self.manage("uninstall").stdout
        for backup in (created[0], *created[-manage_install.BACKUPS_KEPT:]):
            self.assertIn(str(manage_install.prefix_path(backup)), report)

    @unittest.skipUnless(sys.platform == "darwin", "安装器使用 macOS 排他改名")
    def test_uninstall_and_failed_install_leave_no_launcher_copy(self):
        self.manage("install", success=False, env=dict(self.env, PYTHON="/usr/bin/false"))
        self.assertFalse(self.prefix.exists())
        self.manage("install")
        report = self.manage("uninstall")
        self.assertEqual(report.stderr, "")
        self.assertNotIn("手动删除", report.stdout)
        self.assertEqual(
            sorted(path.relative_to(self.prefix).as_posix() for path in self.prefix.rglob("*")),
            ["bin", "share", "share/daily-fortune", "share/daily-fortune/state"],
        )

    @unittest.skipUnless(sys.platform == "darwin", "安装器使用 macOS 排他改名")
    def test_install_from_virtual_environment_outlives_the_environment(self):
        environment = self.root / "project venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(environment)], check=True, timeout=60)
        env = dict(self.env, PATH=f"{environment}/bin:/usr/bin:/bin")
        del env["PYTHON"]
        installed = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--prefix", str(self.prefix)],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertNotIn(str(environment), self.launcher.read_text(encoding="utf-8"))
        shutil.rmtree(environment)
        self.assertIn("今日运势", self.run_installed("--version"))

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 符号链接")
    def test_virtual_environment_resolves_to_the_stable_entry_it_came_from(self):
        def executable(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\n", encoding="utf-8")
            path.chmod(0o755)
            return path

        patch_release = executable(self.root / "Cellar/3.15.2/bin/python3")
        stable = self.root / "opt/python@3.15/bin/python3"
        stable.parent.mkdir(parents=True)
        stable.symlink_to(patch_release)
        python = self.root / "venv/bin/python3"
        python.parent.mkdir(parents=True)
        python.symlink_to(patch_release)
        config = self.root / "venv/pyvenv.cfg"
        config.write_text(f"home = {stable.parent}\nexecutable = {patch_release}\n", encoding="utf-8")
        self.assertEqual(manage_install._base_interpreter(str(python)), str(stable))
        # "home" may also hold a python3 of another version; never switch to that one.
        stable.unlink()
        executable(stable)
        self.assertEqual(manage_install._base_interpreter(str(python)), str(patch_release))
        self.assertEqual(manage_install._base_interpreter(str(stable)), str(stable))

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX flock")
    def test_waiting_for_another_installer_is_announced_and_bounded(self):
        prefix = manage_install.prefix_path(self.prefix)
        output = io.StringIO()
        other = os.open("/", os.O_RDONLY)
        try:
            manage_install.fcntl.flock(other, manage_install.fcntl.LOCK_EX)  # type: ignore[attr-defined]
            with patch.object(manage_install, "LOCK_WAIT_SECONDS", 0.5), redirect_stderr(output), \
                    self.assertRaisesRegex(manage_install.InstallError, "超过 0.5 秒"), \
                    manage_install.installation_lock(prefix):
                self.fail("the lock is held elsewhere")
            self.assertEqual(output.getvalue().count("正在等待其他安装"), 1)
        finally:
            os.close(other)
        with manage_install.installation_lock(prefix):
            pass

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_finder_metadata_never_blocks_maintenance(self):
        self.manage("install")
        (release,) = (self.base / "app/releases").iterdir()
        folders = (self.base, self.base / "app", self.base / "app/releases", release, release / "daily_fortune")
        for action in ("update", "uninstall"):
            for folder in folders:
                (folder / ".DS_Store").write_bytes(b"finder")
            self.manage(action)
        (self.base / ".DS_Store").write_bytes(b"finder")
        self.manage("install")
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_repair_replaces_a_damaged_installation_and_keeps_draw_history(self):
        def package():
            (release,) = (self.base / "app/releases").iterdir()
            return release / "daily_fortune"

        def damage_modules():
            (package() / "content.py").write_bytes((package() / "content.py").read_bytes() + b"# my edit\n")
            (package() / "followup.py").unlink()
            broken = subprocess.run([str(self.launcher)], capture_output=True, text=True, env=self.env)
            self.assertEqual(broken.returncode, 1)
            self.assertIn("程序文件缺失或不完整", broken.stderr)
            self.assertNotIn("Traceback", broken.stderr)

        def damage_transaction():
            pending = self.base / manage_install.TRANSACTION
            pending.mkdir()
            (pending / "journal.json").write_text("{truncated", encoding="utf-8")

        cases = (
            (damage_modules, "缺失：releases/"),
            (lambda: (self.base / "receipt.json").unlink(), "未找到普通安装清单"),
            (lambda: self.launcher.unlink(), "文件已改动、缺失"),
            (damage_transaction, "安装恢复记录损坏"),
        )
        for number, (damage, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                self.prefix = manage_install.prefix_path(self.root / f"repair {number}")
                self.manage("install")
                self.run_installed()
                state = {path.name: path.read_bytes() for path in (self.base / "state").iterdir()}
                damage()
                damaged = {path.read_bytes() for path in self.base.joinpath("app").rglob("*.py")}
                for action in ("update", "uninstall"):
                    failure = self.manage(action, success=False).stderr
                    self.assertIn(reason, failure)
                    self.assertIn(f"sh update.sh --repair --prefix {shlex.quote(str(self.prefix))}", failure)
                self.manage("update", "--repair")
                self.assertIn("同日诸元未变", self.run_installed())
                self.assertEqual(state, {path.name: path.read_bytes() for path in (self.base / "state").iterdir()})
                (archive,) = self.base.parent.glob("daily-fortune-preserved-*")
                self.assertEqual({path.read_bytes() for path in archive.joinpath("app").rglob("*.py")}, damaged)
                self.manage("update")
                self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_repair_that_cannot_finish_changes_nothing(self):
        def snapshot():
            return {path: path.read_bytes() for path in self.prefix.rglob("*") if path.is_file()}

        self.manage("install")
        (module,) = self.base.glob("app/releases/*/daily_fortune/engine.py")
        module.write_bytes(module.read_bytes() + b"# my edit\n")
        before = snapshot()
        # A second command of the same name on PATH makes a fresh installation impossible.
        other = self.root / "other bin"
        other.mkdir()
        (other / "今日运势").write_text("#!/bin/sh\n", encoding="utf-8")
        (other / "今日运势").chmod(0o755)
        failure = self.manage(
            "update", "--repair", success=False, env=dict(self.env, PATH=f"{other}{os.pathsep}{self.env['PATH']}"),
        )
        self.assertIn("PATH 已有同名命令", failure.stderr)
        self.assertEqual(snapshot(), before)
        self.assertEqual(list(self.base.parent.glob("daily-fortune-preserved-*")), [])

        self.launcher.write_text("#!/bin/sh\necho my own command\n", encoding="utf-8")
        before = snapshot()
        self.assertIn("不是由安装器生成", self.manage("update", "--repair", success=False).stderr)
        self.assertEqual(snapshot(), before)

        misuse = subprocess.run(
            [sys.executable, "-I", "-B", str(MANAGER), "uninstall", "--repair", "--prefix", str(self.prefix)],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(misuse.returncode, 2)
        self.assertEqual(snapshot(), before)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_ctrl_c_during_switch_restores_and_exits_as_interrupted(self):
        self.manage("install")
        payloads = manage_install._source_payloads()
        payloads["daily_fortune/__init__.py"] += b"\n# Different staged source\n"
        receipt = (self.base / "receipt.json").read_bytes()
        releases = manage_install.prefix_path(self.prefix) / manage_install.APP / "releases"
        rename = manage_install.rename_exclusive

        def press_ctrl_c(source, target):
            if Path(target).parent == releases:
                raise KeyboardInterrupt
            rename(source, target)

        errors = io.StringIO()
        with patch.dict(os.environ, self.env), \
                patch.object(sys, "argv", ["manage_install.py", "update", "--prefix", str(self.prefix)]), \
                patch.object(manage_install, "_source_payloads", return_value=payloads), \
                patch.object(manage_install, "rename_exclusive", side_effect=press_ctrl_c), \
                redirect_stderr(errors):
            status = manage_install.main()
        self.assertEqual(status, 130)
        self.assertEqual(errors.getvalue().split(), ["已恢复原版本。", "更新已中断。"])
        self.assertEqual((self.base / "receipt.json").read_bytes(), receipt)
        self.assertIn("今日运势", self.run_installed("--version"))

    @unittest.skipUnless(sys.platform == "darwin", "安装器使用 macOS 排他改名")
    def test_interrupting_commit_marker_removal_never_blocks_later_runs(self):
        remove_marker = manage_install._remove_committed_marker

        def interrupted(action, step):
            """Press Ctrl-C at the N-th disk change made while the commit marker is removed."""
            changes = 0

            def counted(function):
                def wrapper(*args, **kwargs):
                    nonlocal changes
                    changes += 1
                    if changes == step:
                        raise KeyboardInterrupt
                    return function(*args, **kwargs)
                return wrapper

            def remove(prefix):
                with patch.multiple(os, **{
                    name: counted(getattr(os, name)) for name in ("mkdir", "unlink", "rmdir", "fsync")
                }), patch.object(
                    manage_install, "_darwin_renamex_np", counted(manage_install._darwin_renamex_np),
                ):
                    remove_marker(prefix)

            with patch.dict(os.environ, self.env), \
                    patch.object(manage_install, "_remove_committed_marker", side_effect=remove), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                try:
                    getattr(manage_install, action)(self.prefix)
                except KeyboardInterrupt:
                    return True
            return False

        for action, follow_ups in (("install", ("update", "uninstall")), ("uninstall", ("install", "uninstall"))):
            step, stopped = 0, True
            while stopped:
                step += 1
                with self.subTest(action=action, step=step):
                    self.prefix = manage_install.prefix_path(self.root / f"marker-{action}-{step}")
                    if action == "uninstall":
                        self.manage("install")
                    stopped = interrupted(action, step)
                    for follow_up in follow_ups:
                        self.manage(follow_up)
            self.assertGreater(step, 1)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_recovers_after_process_termination(self):
        live_interrupt_driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
pending_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
target_ops = int(sys.argv.pop(1))
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
in_live = False
live_ops = 0

def on_live_op():
    global live_ops
    live_ops += 1
    if live_ops == target_ops:
        os._exit(73)

def wrapped_rename(source, target):
    global in_live
    orig_rename(source, target)
    if Path(target) == pending_dir:
        in_live = True
        if target_ops == 0:
            os._exit(73)
        return
    if in_live:
        on_live_op()

def wrapped_swap(source, target):
    orig_swap(source, target)
    if in_live:
        on_live_op()

manage_install.rename_exclusive = wrapped_rename
manage_install.rename_swap = wrapped_swap
raise SystemExit(manage_install.main())
"""
        recovery_interrupt_driver = """
import os
import sys
from scripts import manage_install

target_ops = int(sys.argv.pop(1))
orig_exec = manage_install._execute_recovery_ops
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
in_recovery = False
recovery_ops = 0

def record_op():
    global recovery_ops
    recovery_ops += 1
    if recovery_ops == target_ops:
        os._exit(73)

def wrapped_exec(ops, **kwargs):
    global in_recovery
    in_recovery = True
    try:
        return orig_exec(ops, **kwargs)
    finally:
        in_recovery = False

def wrapped_rename(source, target):
    orig_rename(source, target)
    if in_recovery:
        record_op()

def wrapped_swap(source, target):
    orig_swap(source, target)
    if in_recovery:
        record_op()

manage_install._execute_recovery_ops = wrapped_exec
manage_install.rename_exclusive = wrapped_rename
manage_install.rename_swap = wrapped_swap
raise SystemExit(manage_install.main())
"""
        expected_version = subprocess.check_output(
            [sys.executable, "-I", "-B", str(ROOT / "main.py"), "--version"], env=self.env, text=True,
        )
        for op in range(0, 9):
            with self.subTest(live_op=op):
                self.prefix = self.root / f"interrupted-live-{op}"
                self.install_previous_release()
                self.run_installed("--plain")
                state = {path.name: path.read_bytes() for path in (self.base / "state").iterdir()}
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", live_interrupt_driver, str(op), "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                pending = self.base / manage_install.TRANSACTION
                self.assertTrue(pending.is_dir())
                self.assertTrue((self.base / "app/main.py").is_file())
                self.assertTrue(self.launcher.is_file())
                self.assertTrue((self.base / "receipt.json").is_file())
                self.assertIn("今日运势", self.run_installed("--version"))

                if op == 8:
                    for r_op in range(1, 6):
                        with self.subTest(recovery_op=r_op):
                            self.prefix = self.root / f"recover-live8-r{r_op}"
                            self.install_previous_release()
                            self.run_installed("--plain")
                            r_state = {path.name: path.read_bytes() for path in (self.base / "state").iterdir()}
                            base_crash = subprocess.run(
                                [sys.executable, "-B", "-c", live_interrupt_driver, "8", "update", "--prefix", str(self.prefix)],
                                cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                            )
                            self.assertEqual(base_crash.returncode, 73, base_crash.stdout + base_crash.stderr)
                            recovery_crash = subprocess.run(
                                [sys.executable, "-B", "-c", recovery_interrupt_driver, str(r_op), "update", "--prefix", str(self.prefix)],
                                cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                            )
                            self.assertEqual(recovery_crash.returncode, 73, recovery_crash.stdout + recovery_crash.stderr)
                            self.assertTrue((self.base / "app/main.py").is_file())
                            self.assertTrue(self.launcher.is_file())
                            self.assertTrue((self.base / "receipt.json").is_file())
                            self.assertIn("今日运势", self.run_installed("--version"))
                            resumed = self.manage("update")
                            self.assertIn("已恢复上次未完成", resumed.stdout)
                            self.assertIn("更新完成", resumed.stdout)
                            self.assertEqual({path.name: path.read_bytes() for path in (self.base / "state").iterdir()}, r_state)
                            self.assertEqual(self.run_installed("--version"), expected_version)
                            self.manage("uninstall")

                    self.prefix = self.root / f"interrupted-live-{op}"

                result = self.manage("update")
                self.assertIn("已恢复上次未完成", result.stdout)
                self.assertIn("更新完成", result.stdout)
                self.assertFalse(pending.exists())
                self.assertEqual({path.name: path.read_bytes() for path in (self.base / "state").iterdir()}, state)
                self.assertEqual(self.run_installed("--version"), expected_version)
                self.assertIn("同日诸元未变", self.run_installed())
                self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_can_replace_a_missing_interpreter(self):
        old_python = self.root / "old-python"
        old_python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        old_python.chmod(0o755)
        with patch.dict(os.environ, dict(self.env, PYTHON=str(old_python)), clear=True), \
                redirect_stdout(io.StringIO()):
            manage_install.install(self.prefix.resolve())
        old_launcher = self.launcher.read_bytes()
        self.assertIn(str(old_python), old_launcher.decode())
        self.run_installed("--plain")
        old_python.rename(self.root / "moved-python")
        result = self.manage("update", env=dict(self.env, PYTHON=""))
        self.assertIn("更新完成", result.stdout)
        self.assertNotEqual(self.launcher.read_bytes(), old_launcher)
        (backup,) = self.base.parent.glob("daily-fortune-backup-*")
        self.assertEqual((backup / "bin/今日运势").read_bytes(), old_launcher)
        self.assertIn("同日诸元未变", self.run_installed())

    def test_install_rejects_missing_and_unrunnable_payloads(self):
        source = self.root / "incomplete-source"
        shutil.copytree(ROOT / "daily_fortune", source / "daily_fortune",
                        ignore=shutil.ignore_patterns("cli.py", "__pycache__"))
        shutil.copy2(ROOT / "main.py", source / "main.py")
        manager = source / "scripts/manage_install.py"
        manager.parent.mkdir()
        shutil.copy2(MANAGER, manager)
        shutil.copy2(ROOT / "scripts/__init__.py", manager.parent / "__init__.py")
        shutil.copytree(
            ROOT / "scripts/installer",
            source / "scripts/installer",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        result = self.manage("install", success=False, manager=manager)
        self.assertIn("daily_fortune/cli.py", result.stderr)
        self.assertFalse(self.prefix.exists())

        (source / "daily_fortune/cli.py").write_text("raise SystemExit('broken CLI fixture')\n", encoding="utf-8")
        result = self.manage("install", success=False, manager=manager)
        self.assertIn("broken CLI fixture", result.stderr)
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.base / "receipt.json").exists())
        self.assertFalse((self.base / "app").exists())

    def test_uninstall_refuses_immutable_launcher_before_mutation(self):
        if sys.platform != "darwin":
            self.skipTest("需要 macOS 不可变文件标志")
        self.manage("install")
        receipt = self.base / "receipt.json"
        recorded = json.loads(receipt.read_text())["files"]
        before = {path: (self.prefix / path).read_bytes() for path in recorded}
        os.chflags(self.launcher, stat.UF_IMMUTABLE)
        try:
            refused = self.manage("uninstall", success=False)
            self.assertIn("不可变", refused.stderr)
            self.assertTrue(receipt.exists())
            self.assertEqual({path: (self.prefix / path).read_bytes() for path in recorded}, before)
        finally:
            os.chflags(self.launcher, 0)
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_initial_install_recovers_after_process_termination(self):
        for move in (1, 2, 3, 4):
            with self.subTest(move=move):
                self.prefix = self.root / f"fresh-interrupted-{move}"
                self.interrupt_after_move("install", move)
                pending = self.base / manage_install.TRANSACTION
                self.assertTrue(pending.is_dir())
                self.assertTrue((pending / "journal.json").is_file())
                result = self.manage("install")
                self.assertIn("已撤销上次未完成的首次安装", result.stdout)
                self.assertIn("安装完成", result.stdout)
                self.assertFalse(pending.exists())
                self.assertIn("今日运势", self.run_installed("--version"))
                self.assertIn("符卡：", self.run_installed("--date", "2026-11-08", "--plain"))
                self.manage("update")
                self.manage("uninstall")

        self.prefix = self.root / "fresh-interrupted-uninstall"
        self.interrupt_after_move("install", 2)
        pending = self.base / manage_install.TRANSACTION
        self.assertTrue((self.base / "app").exists())
        uninstalled = self.manage("uninstall")
        self.assertIn("已撤销上次未完成的首次安装", uninstalled.stdout)
        self.assertIn("卸载完成", uninstalled.stdout)
        self.assertFalse(pending.exists())
        self.assertFalse((self.base / "app").exists())
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.base / "receipt.json").exists())
        self.manage("install")
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")

        self.prefix = self.root / "fresh-interrupted-update"
        self.interrupt_after_move("install", 2)
        pending = self.base / manage_install.TRANSACTION
        updated = self.manage("update")
        self.assertIn("已撤销上次未完成的首次安装", updated.stdout)
        self.assertIn("安装完成", updated.stdout)
        self.assertFalse(pending.exists())
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_recovery_preserves_unknown_files_in_transaction_and_allows_maintenance(self):
        self.prefix = self.root / "preserve-update"
        self.install_previous_release()
        self.run_installed("--plain")
        self.interrupt_after_move("update", 2)
        pending = self.base / manage_install.TRANSACTION
        note = pending / "user-debug-note.txt"
        note.write_text("keep me", encoding="utf-8")
        extra_dir = pending / "extra-dir"
        extra_dir.mkdir()
        (extra_dir / "backup.txt").write_text("backup data", encoding="utf-8")

        result = self.manage("update")
        self.assertIn("已恢复上次未完成", result.stdout)
        self.assertIn("更新完成", result.stdout)
        self.assertIn("已保留至", result.stderr)
        self.assertIn("user-debug-note.txt", result.stderr)
        self.assertFalse(pending.exists())
        (preserved,) = self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
        self.assertEqual((preserved / "user-debug-note.txt").read_text(encoding="utf-8"), "keep me")
        self.assertEqual((preserved / "extra-dir/backup.txt").read_text(encoding="utf-8"), "backup data")
        self.assertIn("同日诸元未变", self.run_installed())
        self.manage("update")
        self.manage("uninstall")
        self.assertEqual((preserved / "user-debug-note.txt").read_text(encoding="utf-8"), "keep me")

        self.prefix = self.root / "preserve-install"
        self.interrupt_after_move("install", 2)
        pending = self.base / manage_install.TRANSACTION
        (pending / "install-note.txt").write_text("keep install note", encoding="utf-8")
        reinstall = self.manage("install")
        self.assertIn("已撤销上次未完成的首次安装", reinstall.stdout)
        self.assertIn("安装完成", reinstall.stdout)
        self.assertIn("install-note.txt", reinstall.stderr)
        self.assertFalse(pending.exists())
        (preserved_install,) = self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
        self.assertEqual((preserved_install / "install-note.txt").read_text(encoding="utf-8"), "keep install note")
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("update")
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_recovery_preserves_unknown_files_inside_saved_app(self):
        def add_app_notes(pending_dir: Path) -> None:
            app_dir = pending_dir / "app"
            (app_dir / "debug-note.txt").write_text("top note", encoding="utf-8")
            (app_dir / "daily_fortune/scratch.txt").write_text("pkg note", encoding="utf-8")
            notes_dir = app_dir / "notes"
            notes_dir.mkdir()
            (notes_dir / "log.txt").write_text("dir note", encoding="utf-8")

        def assert_preserved(preserved_dir: Path) -> None:
            quarantined = preserved_dir / ".preserved-from-app"
            self.assertEqual((preserved_dir / "app/debug-note.txt").read_text(encoding="utf-8"), "top note")
            self.assertEqual(
                (quarantined / "daily_fortune/scratch.txt").read_text(encoding="utf-8"), "pkg note"
            )
            self.assertEqual((preserved_dir / "app/notes/log.txt").read_text(encoding="utf-8"), "dir note")

        for action, success in (("update", True), ("uninstall", True), ("install", False)):
            with self.subTest(action=action):
                self.prefix = self.root / f"preserve-in-app-{action}"
                self.install_previous_release()
                self.run_installed("--plain")
                self.interrupt_after_move("update", 5)
                pending = self.base / manage_install.TRANSACTION
                self.assertTrue((pending / "app/daily_fortune").is_dir())
                self.assertTrue((self.base / "app").is_dir())
                add_app_notes(pending)

                result = self.manage(action, success=success)
                self.assertIn("已恢复上次未完成", result.stdout)
                self.assertIn("已保留至", result.stderr)
                self.assertFalse(pending.exists())
                (preserved,) = self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
                assert_preserved(preserved)

                if action == "update":
                    self.assertIn("更新完成", result.stdout)
                    self.assertIn("今日运势", self.run_installed("--version"))
                    self.manage("uninstall")
                elif action == "uninstall":
                    self.assertIn("卸载完成", result.stdout)
                    self.assertFalse((self.base / "app").exists())
                    self.manage("install")
                    self.assertIn("今日运势", self.run_installed("--version"))
                    self.manage("uninstall")
                else:
                    self.assertTrue((self.base / "app").is_dir())
                    self.assertIn("今日运势 1.5.0", self.run_installed("--version"))
                    self.manage("update")
                    self.assertIn("今日运势", self.run_installed("--version"))
                    self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_recovery_preserves_transaction_when_staged_dir_is_unreadable(self):
        self.prefix = self.root / "unreadable-staged"
        self.install_previous_release()
        self.run_installed("--plain")
        self.interrupt_after_move("update", 2)
        pending = self.base / manage_install.TRANSACTION
        staged = pending / "new"
        staged.chmod(0o000)
        try:
            if os.access(staged, os.R_OK):
                staged.chmod(0o700)
                self.skipTest("当前账号绕过目录读权限，不能可靠模拟不可列举目录。")
            result = self.manage("update")
        finally:
            for directory in (staged, *self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*/new")):
                if directory.exists():
                    directory.chmod(0o700)
        self.assertIn("已恢复上次未完成", result.stdout)
        self.assertIn("更新完成", result.stdout)
        self.assertIn("已保留至", result.stderr)
        self.assertFalse(pending.exists())
        (preserved,) = self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
        self.assertTrue((preserved / "new").is_dir())
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")

    def test_install_and_uninstall_succeed_with_read_only_share_parent(self):
        self.prefix = self.root / "readonly-share"
        (self.prefix / "bin").mkdir(parents=True)
        self.base.mkdir(parents=True)
        share_dir = self.base.parent
        share_dir.chmod(0o555)
        try:
            if os.access(share_dir, os.W_OK):
                self.skipTest("当前账号绕过目录写权限，不能可靠模拟只读父目录。")
            installed = self.manage("install")
            self.assertIn("安装完成", installed.stdout)
            self.assertIn("今日运势", self.run_installed("--version"))
            uninstalled = self.manage("uninstall")
            self.assertIn("卸载完成", uninstalled.stdout)
        finally:
            share_dir.chmod(0o755)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_staging_interruption_before_journal_is_cleaned_on_retry(self):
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
                self.prefix = self.root / f"staging-{action}"
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", driver, "install", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                staging = self.base / manage_install.STAGING
                self.assertTrue(staging.is_dir())
                self.assertTrue((staging / "new/app/main.py").is_file())
                self.assertTrue((staging / manage_install.JOURNAL).is_file())

                retried = self.manage(action)
                self.assertIn("已撤销上次未完成的首次安装", retried.stdout)
                self.assertIn(expected_marker, retried.stdout)
                self.assertFalse(staging.exists())
                self.assertEqual(list(self.base.parent.glob(".daily-fortune-prepare-*")), [])
                self.assertEqual(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}*")), [])
                self.assertEqual(
                    list((self.prefix / "bin").glob(f"{manage_install.STAGED_LAUNCHER_PREFIX}*")),
                    [],
                )
                if action == "uninstall":
                    self.assertFalse((self.base / "app").exists())
                else:
                    self.assertIn("今日运势", self.run_installed("--version"))
                    self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_retire_change_preserves_unknown_entries_on_uninstall(self):
        self.manage("install")
        files = manage_install.check_installation(self.prefix, removing=True)
        pending = self.base / manage_install.TRANSACTION
        with manage_install.prepare_change(self.prefix, old_files=files, new_files=None) as draft:
            for _, slot in manage_install.change_paths(self.prefix, files, None):
                (draft / slot).parent.mkdir(parents=True, exist_ok=True)
            manage_install.rename_exclusive(draft, pending)
        self.assertTrue((pending / manage_install.JOURNAL).is_file())
        for live, slot in manage_install.change_paths(self.prefix, files, None):
            manage_install.rename_exclusive(live, pending / slot)
        (pending / "extra.txt").write_text("do not delete", encoding="utf-8")
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            destination = manage_install.retire_change(
                self.prefix, pending, old_files=files, new_files=None, phase="uninstalled",
            )
        self.assertIn("extra.txt", stderr.getvalue())
        self.assertEqual((destination / "extra.txt").read_text(encoding="utf-8"), "do not delete")
        self.assertFalse(pending.exists())
        self.manage("install")
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_uninstall_recovers_after_process_termination(self):
        self.manage("install")
        self.run_installed("--plain")
        receipt = (self.base / "receipt.json").read_bytes()
        self.interrupt_after_move("uninstall", 3)
        self.assertFalse(self.launcher.exists())
        self.assertEqual((self.base / "receipt.json").read_bytes(), receipt)
        self.assertIn("已恢复上次未完成", self.manage("update").stdout)
        self.assertEqual((self.base / "receipt.json").read_bytes(), receipt)
        self.assertIn("同日诸元未变", self.run_installed())
        self.manage("uninstall")

    def test_existing_command_file_is_never_overwritten(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("sentinel", encoding="utf-8")
        self.manage("install", success=False)
        self.assertEqual(self.launcher.read_text(), "sentinel")
        self.assertFalse(self.base.exists())

    def test_existing_path_command_is_rejected(self):
        other = self.root / "other-bin"
        other.mkdir()
        command = other / "今日运势"
        command.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        command.chmod(0o755)
        env = dict(self.env, PATH=str(other) + os.pathsep + self.env["PATH"])
        result = self.manage("install", success=False, env=env)
        self.assertIn("PATH", result.stderr)
        self.assertFalse(self.prefix.exists())

    def test_second_install_is_rejected(self):
        self.manage("install")
        original = self.launcher.read_bytes()
        self.manage("install", success=False)
        self.assertEqual(original, self.launcher.read_bytes())

    def test_unwritable_prefix_has_clear_error(self):
        self.prefix.mkdir()
        self.prefix.chmod(0o500)
        try:
            if os.access(self.prefix, os.W_OK):
                self.skipTest("当前账号绕过目录写权限，不能可靠模拟权限不足。")
            result = self.manage("install", success=False)
            self.assertIn("安装失败", result.stderr)
            self.assertFalse(self.launcher.exists())
        finally:
            self.prefix.chmod(0o700)

    def test_uninstall_preflights_all_removal_parent_permissions(self):
        # Each of these directories is the parent of an unlink or rmdir.
        self.manage("install")
        (rid_dir,) = (self.base / "app/releases").iterdir()
        rel_rid = rid_dir.relative_to(self.prefix).as_posix()
        self.manage("uninstall")
        for relative in (
            "bin",
            "share/daily-fortune",
            "share/daily-fortune/app",
            "share/daily-fortune/app/releases",
            rel_rid,
            f"{rel_rid}/daily_fortune",
        ):
            with self.subTest(relative=relative):
                self.manage("install")
                receipt_path = self.base / "receipt.json"
                recorded = json.loads(receipt_path.read_text())["files"]
                before = {path: (self.prefix / path).read_bytes() for path in recorded}
                parent = self.prefix / relative
                parent.chmod(0o500)
                try:
                    if os.access(parent, os.W_OK):
                        self.skipTest("当前账号绕过目录写权限，不能可靠模拟权限不足。")
                    result = self.manage("uninstall", success=False)
                    self.assertIn("权限", result.stderr)
                    self.assertEqual(before, {path: (self.prefix / path).read_bytes() for path in recorded})
                    self.assertTrue(receipt_path.exists())
                finally:
                    parent.chmod(0o755)
                # Restoring permission must allow a clean retry without repair.
                self.manage("uninstall")

    def test_uninstall_requires_directory_execute_permission(self):
        self.manage("install")
        parent = next((self.base / "app/releases").glob("*/daily_fortune"))
        parent.chmod(0o600)
        try:
            if os.access(parent, os.X_OK):
                self.skipTest("当前账号绕过目录执行权限，不能可靠模拟权限不足。")
            result = self.manage("uninstall", success=False)
            self.assertIn("权限", result.stderr)
            self.assertTrue(self.launcher.exists())
            self.assertTrue((self.base / "app/main.py").exists())
            self.assertTrue((self.base / "receipt.json").exists())
        finally:
            parent.chmod(0o755)
        self.manage("uninstall")

    @unittest.skipIf(os.name == "nt", "POSIX 文件系统锁")
    def test_installation_lock_serializes_posix_operations(self):
        holding = threading.Event()
        release = threading.Event()
        acquired = threading.Event()

        def first():
            with manage_install.installation_lock(self.prefix):
                holding.set()
                if not release.wait(5):
                    raise RuntimeError("test lock was not released")

        def second():
            if not holding.wait(5):
                raise RuntimeError("first operation did not acquire lock")
            with manage_install.installation_lock(self.prefix):
                acquired.set()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first_result = pool.submit(first)
            self.assertTrue(holding.wait(5))
            second_result = pool.submit(second)
            try:
                self.assertFalse(acquired.wait(0.2))
            finally:
                release.set()
            first_result.result(timeout=5)
            second_result.result(timeout=5)
        self.assertTrue(acquired.is_set())

    def test_failed_uninstall_rolls_back_published_moves(self):
        self.manage("install")
        rename = manage_install.rename_exclusive

        def fail_launcher_move(source, target):
            if source == self.launcher:
                raise OSError("simulated launcher move failure")
            rename(source, target)

        with patch.object(manage_install, "rename_exclusive", side_effect=fail_launcher_move):
            with self.assertRaisesRegex(manage_install.InstallError, "已恢复原版本"):
                manage_install.uninstall(self.prefix)

        self.assertTrue(os.access(self.launcher, os.X_OK))
        manage_install.check_installation(self.prefix)
        self.assertIn("今日运势", self.run_installed("--version"))
        self.assertFalse(any(path.name == manage_install.TRANSACTION
                             for path in self.base.iterdir()))
        self.manage("uninstall")

    def test_windows_install_entrypoint_recovers_pending_change(self):
        with patch.object(manage_install, "WINDOWS", True), \
                patch.object(manage_install, "check_install_target"), \
                patch.object(manage_install, "installation_lock", return_value=nullcontext()), \
                patch.object(manage_install, "recover_change", return_value=True) as recover, \
                patch.object(manage_install, "install") as action, \
                patch.object(sys, "argv", ["manage_install.py", "install", "--prefix", str(self.prefix)]), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(manage_install.main(), 0)
        recover.assert_called_once_with(self.prefix.resolve())
        action.assert_called_once_with(self.prefix.resolve())
        self.assertIn("已恢复上次未完成", output.getvalue())

    def test_modified_program_refuses_all_removal(self):
        self.manage("install")
        main = self.base / "app/main.py"
        main.write_bytes(main.read_bytes() + b"\n# local customization\n")
        result = self.manage("uninstall", success=False)
        self.assertIn("改动", result.stderr)
        self.assertTrue(self.launcher.exists())
        self.assertTrue((self.base / "receipt.json").exists())

    def test_unknown_file_refuses_all_removal(self):
        self.manage("install")
        note = self.base / "app/personal-note.txt"
        note.write_text("must survive", encoding="utf-8")
        self.manage("uninstall", success=False)
        self.assertEqual(note.read_text(), "must survive")
        self.assertTrue(self.launcher.exists())

    def test_missing_file_refuses_all_removal(self):
        self.manage("install")
        (self.base / "app/main.py").unlink()
        self.manage("uninstall", success=False)
        self.assertTrue(self.launcher.exists())

    def test_unknown_directory_refuses_all_removal(self):
        self.manage("install")
        (self.base / "app/extra").mkdir()
        self.manage("uninstall", success=False)
        self.assertTrue(self.launcher.exists())

    def test_symlink_target_is_never_followed(self):
        self.manage("install")
        main = self.base / "app/main.py"
        outside = self.root / "outside.py"
        outside.write_bytes(main.read_bytes())
        main.unlink()
        main.symlink_to(outside)
        self.manage("uninstall", success=False)
        self.assertTrue(main.is_symlink())
        self.assertTrue(outside.exists())
        self.assertTrue(self.launcher.exists())

    def test_symlink_install_directory_is_rejected(self):
        self.prefix.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (self.prefix / "share").symlink_to(outside, target_is_directory=True)
        self.manage("install", success=False)
        self.assertEqual(list(outside.iterdir()), [])

    def test_manifest_traversal_is_rejected(self):
        self.manage("install")
        outside = self.root / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        receipt_path = self.base / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["files"]["../outside.txt"] = hashlib.sha256(outside.read_bytes()).hexdigest()
        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        self.manage("uninstall", success=False)
        self.assertEqual(outside.read_text(), "keep")
        self.assertTrue(self.launcher.exists())

    def test_corrupt_manifest_is_rejected(self):
        self.manage("install")
        (self.base / "receipt.json").write_text("{", encoding="utf-8")
        self.manage("uninstall", success=False)
        self.assertTrue(self.launcher.exists())

    def test_installer_rejects_invalid_or_relative_home_paths(self):
        with patch.object(Path, "home", return_value=Path("relative-home")):
            with self.assertRaisesRegex(manage_install.InstallError, "绝对路径"):
                manage_install.default_prefix()
        with self.assertRaisesRegex(manage_install.InstallError, "无法解析安装根目录"):
            manage_install.prefix_path("~daily-fortune-user-that-does-not-exist/install")
        for invalid in ("", " ", "\t\n"):
            with self.subTest(invalid=invalid), \
                    self.assertRaisesRegex(manage_install.InstallError, "不能为空"):
                manage_install.prefix_path(invalid)

    def test_invalid_path_entry_does_not_break_successful_install(self):
        env = dict(
            self.env,
            PATH=os.pathsep.join((
                "/usr/bin",
                "/bin",
                "~daily-fortune-user-that-does-not-exist/bin",
            )),
        )
        result = self.manage("install", env=env)
        self.assertIn("安装完成", result.stdout)
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall", env=env)

    def test_launcher_preserves_selected_symlink_path(self):
        python_link = self.root / "selected-python"
        python_link.symlink_to(sys.executable)
        with patch.dict(os.environ, {"PYTHON": str(python_link)}):
            launcher = manage_install.launcher_bytes(self.prefix).decode("utf-8")
        self.assertIn(str(python_link), launcher)
        self.assertNotIn(str(python_link.resolve()), launcher)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_recovery_cleanup_keeps_launcher_guard_after_unlink_interrupt(self):
        cleanup = self.base / f"{manage_install.CLEANUP_PREFIX}recovered-{'a' * 32}"
        launcher = cleanup / manage_install.LAUNCHER
        launcher.parent.mkdir(parents=True)
        raw = b"#!/bin/sh\necho protected launcher\n"
        edited = b"#!/bin/sh\necho protected EDITOR!!\n"
        self.assertEqual(len(raw), len(edited))
        launcher.write_bytes(raw)
        info = launcher.lstat()
        item = manage_install._VerifiedFile(
            rel=manage_install.LAUNCHER.as_posix(),
            rel_path=manage_install.LAUNCHER,
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(raw),
        )
        original_unlink = Path.unlink
        held = os.open(launcher, os.O_RDWR)
        try:
            def interrupt_after_unlink(path, *args, **kwargs):
                try:
                    watched = path.lstat().st_ino == info.st_ino
                except OSError:
                    watched = False
                if watched:
                    os.lseek(held, 0, os.SEEK_SET)
                    os.write(held, edited)
                    os.fsync(held)
                    original_unlink(path, *args, **kwargs)
                    raise KeyboardInterrupt
                return original_unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", new=interrupt_after_unlink):
                with self.assertRaises(KeyboardInterrupt):
                    manage_install._unlink_verified_file(
                        cleanup,
                        item,
                        prefix=self.prefix,
                    )
        finally:
            os.close(held)
        self.assertFalse(launcher.exists())
        guards = list(launcher.parent.glob(f".daily-fortune-unlink-guard-*-{launcher.name}"))
        self.assertEqual(len(guards), 1)
        self.assertEqual(guards[0].read_bytes(), edited)
        manage_install._cleanup_stale_staging(self.prefix)
        surviving = [
            path
            for path in self.base.parent.rglob("*")
            if path.is_file() and path.read_bytes() == edited
        ]
        self.assertTrue(surviving)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 原子路径替换语义")
    def test_recovery_cleanup_rejects_atomic_replacement_before_unlink(self):
        cleanup = self.base / f"{manage_install.CLEANUP_PREFIX}recovered-{'1' * 32}"
        launcher = cleanup / manage_install.LAUNCHER
        launcher.parent.mkdir(parents=True)
        original = b"#!/bin/sh\necho original-inode\n"
        replacement = b"#!/bin/sh\necho replacement-!!\n"
        self.assertEqual(len(original), len(replacement))
        launcher.write_bytes(original)
        info = launcher.lstat()
        item = manage_install._VerifiedFile(
            rel=manage_install.LAUNCHER.as_posix(),
            rel_path=manage_install.LAUNCHER,
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(original),
        )
        real_rename = manage_install.rename_exclusive
        replaced = False

        def replace_before_quarantine(source, target):
            nonlocal replaced
            if (
                not replaced
                and Path(source) == launcher
                and Path(target).parent.name.startswith(
                    f".{launcher.name}.unlink-"
                )
            ):
                replaced = True
                temp = launcher.with_name(launcher.name + ".replacement")
                temp.write_bytes(replacement)
                os.replace(temp, launcher)
            real_rename(source, target)

        with patch.object(
            manage_install,
            "rename_exclusive",
            side_effect=replace_before_quarantine,
        ):
            issue = manage_install._unlink_verified_file(
                cleanup,
                item,
                prefix=self.prefix,
            )
        self.assertTrue(replaced)
        self.assertIsNotNone(issue)
        self.assertEqual(launcher.read_bytes(), replacement)
        guards = list(launcher.parent.glob(f".daily-fortune-unlink-guard-*-{launcher.name}"))
        self.assertEqual(len(guards), 1)
        self.assertEqual(guards[0].read_bytes(), original)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_recovery_cleanup_archives_last_launcher_name_before_unlink(self):
        launcher = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / f"{manage_install.STAGED_LAUNCHER_PREFIX}{'2' * 32}"
        )
        launcher.parent.mkdir(parents=True)
        raw = b"#!/bin/sh\necho last-name original\n"
        edited = b"#!/bin/sh\necho last-name EDITED!!\n"
        self.assertEqual(len(raw), len(edited))
        launcher.write_bytes(raw)
        info = launcher.lstat()
        item = manage_install._VerifiedFile(
            rel=launcher.relative_to(self.prefix).as_posix(),
            rel_path=launcher.relative_to(self.prefix),
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(raw),
        )
        held = os.open(launcher, os.O_RDWR)
        original_unlink = Path.unlink

        def interrupt_after_guard_unlink(path, *args, **kwargs):
            try:
                watched = (
                    path.lstat().st_ino == info.st_ino
                    and path.name.startswith(".daily-fortune-unlink-guard-")
                )
            except OSError:
                watched = False
            original_unlink(path, *args, **kwargs)
            if watched:
                os.lseek(held, 0, os.SEEK_SET)
                os.write(held, edited)
                os.fsync(held)
                raise KeyboardInterrupt

        try:
            with patch.object(Path, "unlink", interrupt_after_guard_unlink):
                with self.assertRaises(KeyboardInterrupt):
                    manage_install._unlink_verified_file(
                        self.prefix,
                        item,
                        prefix=self.prefix,
                    )
        finally:
            os.close(held)
        archived = [
            path
            for path in self.prefix.rglob("*")
            if (
                path.is_file()
                and path.parent.name.startswith(
                    manage_install.UNLINK_PRESERVED_PREFIX
                )
                and path.read_bytes() == edited
            )
        ]
        self.assertEqual(len(archived), 1)
        self.assertFalse(launcher.exists())

    def test_windows_cleanup_accepts_different_fstat_inode_representation(self):
        target = self.root / "verified.txt"
        raw = b"verified windows file\n"
        target.write_bytes(raw)
        info = target.lstat()
        item = manage_install._VerifiedFile(
            rel=target.name,
            rel_path=Path(target.name),
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(raw),
        )
        original_fstat = os.fstat

        class WindowsStatView:
            def __init__(self, info):
                self._info = info

            def __getattr__(self, name):
                if name == "st_ino":
                    return self._info.st_ino + 1
                if name in {"st_mtime_ns", "st_ctime_ns"}:
                    return getattr(self._info, name) + 1
                return getattr(self._info, name)

        def windows_fstat(fd):
            return WindowsStatView(original_fstat(fd))

        with (
            patch.object(manage_install.sys, "platform", "win32"),
            patch.object(manage_install.os, "fstat", side_effect=windows_fstat),
        ):
            issue = manage_install._unlink_verified_file(
                self.root,
                item,
                verify_identity=True,
            )
        self.assertIsNone(issue)
        self.assertFalse(target.exists())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 文件恢复语义")
    def test_restore_sync_failure_keeps_named_temporary_copy(self):
        source = self.root / "restore-source"
        target = self.root / "restore-target"
        raw = b"saved edit before restore fsync\n"
        source.write_bytes(raw)
        source.chmod(0o600)
        info = source.lstat()
        with source.open("rb") as stream:
            source.unlink()
            with patch.object(
                manage_install.os,
                "fsync",
                side_effect=OSError(errno.EIO, "injected restore fsync failure"),
            ):
                with self.assertRaisesRegex(
                    manage_install.InstallError,
                    "临时副本已保留",
                ):
                    manage_install._restore_unlinked_stream(stream, target, info)
        temporaries = list(self.root.glob(f".{target.name}.restore-*"))
        self.assertEqual(len(temporaries), 1)
        self.assertEqual(temporaries[0].read_bytes(), raw)
        self.assertFalse(target.exists())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX unlink/quarantine 语义")
    def test_unlink_directory_sync_failure_recovers_open_edit(self):
        target = self.root / "unlink-sync-recovery"
        original = b"unlink original payload\n"
        edited = b"unlink edited-- payload\n"
        self.assertEqual(len(original), len(edited))
        target.write_bytes(original)
        target.chmod(0o700)
        info = target.lstat()
        item = manage_install._VerifiedFile(
            rel=target.name,
            rel_path=Path(target.name),
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(original),
        )
        held = os.open(target, os.O_RDWR)
        original_unlink = Path.unlink
        sync_calls = 0

        def edit_after_quarantine_unlink(path, missing_ok=False):
            try:
                watched = path.lstat().st_ino == item.ino
            except OSError:
                watched = False
            original_unlink(path, missing_ok=missing_ok)
            if watched:
                os.lseek(held, 0, os.SEEK_SET)
                os.write(held, edited)
                os.fsync(held)

        def fail_post_unlink_sync(path):
            nonlocal sync_calls
            sync_calls += 1
            if sync_calls == 4:
                raise manage_install.InstallError("injected post-unlink directory sync failure")

        try:
            with patch.object(Path, "unlink", edit_after_quarantine_unlink), \
                    patch.object(
                        manage_install,
                        "_fsync_dir_required",
                        side_effect=fail_post_unlink_sync,
                    ):
                issue = manage_install._unlink_verified_file(
                    self.root,
                    item,
                    verify_identity=True,
                )
        finally:
            os.close(held)
        self.assertIsNotNone(issue)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), edited)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_recovery_cleanup_keeps_untouched_launcher_guard_for_preservation(self):
        cleanup = self.base / f"{manage_install.CLEANUP_PREFIX}recovered-{'b' * 32}"
        launcher = cleanup / manage_install.LAUNCHER
        launcher.parent.mkdir(parents=True)
        raw = b"#!/bin/sh\necho clean launcher\n"
        launcher.write_bytes(raw)
        info = launcher.lstat()
        item = manage_install._VerifiedFile(
            rel=manage_install.LAUNCHER.as_posix(),
            rel_path=manage_install.LAUNCHER,
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(raw),
        )
        inspection = manage_install._TreeInspection(
            unknown=[],
            files=[item],
            dirs=[manage_install.LAUNCHER.parent],
        )
        self.assertEqual(
            manage_install._delete_verified_tree(
                cleanup,
                inspection,
                prefix=self.prefix,
            ),
            [],
        )
        self.assertFalse(cleanup.exists())
        self.assertFalse(launcher.exists())
        self.assertEqual(
            list(launcher.parent.glob(f".daily-fortune-unlink-guard-*-{launcher.name}")),
            [],
        )

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_recovery_cleanup_guard_fsync_failure_keeps_named_archive(self):
        cleanup = self.base / f"{manage_install.CLEANUP_PREFIX}recovered-{'0' * 32}"
        launcher = cleanup / manage_install.LAUNCHER
        launcher.parent.mkdir(parents=True)
        raw = b"#!/bin/sh\necho fsync guard\n"
        launcher.write_bytes(raw)
        info = launcher.lstat()
        item = manage_install._VerifiedFile(
            rel=manage_install.LAUNCHER.as_posix(),
            rel_path=manage_install.LAUNCHER,
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(raw),
        )
        calls = 0

        def fail_root_sync(path):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise manage_install.InstallError("injected archive-root fsync failure")

        with patch.object(
            manage_install,
            "_fsync_dir_required",
            side_effect=fail_root_sync,
        ):
            issue = manage_install._unlink_verified_file(
                cleanup,
                item,
                verify_identity=True,
                prefix=self.prefix,
            )
        self.assertIsNotNone(issue)
        self.assertTrue(
            any(
                path.is_file() and path.read_bytes() == raw
                for path in self.base.parent.rglob("*")
            )
        )

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_registered_staged_launcher_cleanup_uses_guard_archive(self):
        self.base.mkdir(parents=True)
        staged_rel = (
            manage_install.LAUNCHER.parent
            / f"{manage_install.STAGED_LAUNCHER_PREFIX}{'7' * 32}"
        )
        staged = self.prefix / staged_rel
        staged.parent.mkdir(parents=True)
        raw = b"#!/bin/sh\necho registered stage\n"
        staged.write_bytes(raw)
        outcome = manage_install._cleanup_registered_bin_file_detailed(
            self.prefix,
            staged_rel.as_posix(),
            [manage_install.digest(raw)],
        )
        self.assertEqual(outcome.status, "cleaned")
        self.assertFalse(staged.exists())
        self.assertEqual(
            [
                path
                for path in staged.parent.iterdir()
                if path.name.startswith(
                    manage_install.STAGED_LAUNCHER_PREFIX
                )
                or path.name.startswith(".daily-fortune-unlink-guard-")
            ],
            [],
        )

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_staging_launcher_cleanup_uses_guard_archive(self):
        cleanup = self.base / manage_install.STAGING
        launcher = cleanup / manage_install.LAUNCHER
        launcher.parent.mkdir(parents=True)
        raw = b"#!/bin/sh\necho staged cleanup\n"
        launcher.write_bytes(raw)
        info = launcher.lstat()
        item = manage_install._VerifiedFile(
            rel=manage_install.LAUNCHER.as_posix(),
            rel_path=manage_install.LAUNCHER,
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(raw),
        )
        inspection = manage_install._TreeInspection(
            unknown=[],
            files=[item],
            dirs=[manage_install.LAUNCHER.parent],
        )
        self.assertEqual(
            manage_install._delete_verified_tree(
                cleanup,
                inspection,
                prefix=self.prefix,
            ),
            [],
        )
        self.assertFalse(cleanup.exists())
        self.assertFalse(
            any(
                path.name.startswith(".daily-fortune-unlink-guard-")
                or path.name.startswith(f".{launcher.name}.unlink-")
                for path in self.prefix.rglob("*")
            )
        )

    def test_preserved_source_record_rebuilds_empty_and_temporary_records(self):
        for kind in (
            "empty-final",
            "partial-final",
            "empty-temp",
            "partial-temp",
            "complete-temp",
        ):
            with self.subTest(kind=kind):
                prefix = self.root / f"preserved-record-{kind}"
                pending = prefix / manage_install.BASE / manage_install.TRANSACTION
                source = pending / manage_install.LAUNCHER
                source.parent.mkdir(parents=True)
                raw = f"launcher {kind}\n".encode("utf-8")
                source.write_bytes(raw)
                expected_hash = manage_install.digest(raw)
                payload = {
                    "schema": 1,
                    "archive": str(
                        prefix
                        / "share"
                        / f"{manage_install.PRESERVED_PREFIX}{'c' * 32}"
                        / manage_install.LAUNCHER
                    ),
                    "expected_hash": expected_hash,
                    "slot": manage_install.LAUNCHER.as_posix(),
                }
                record = pending / manage_install.PRESERVED_SOURCE_RECORD
                temp = pending / manage_install.PRESERVED_SOURCE_TEMP_RECORD
                if kind == "empty-final":
                    record.write_bytes(b"")
                elif kind == "partial-final":
                    record.write_bytes(b'{"schema":1')
                elif kind == "empty-temp":
                    temp.write_bytes(b"")
                elif kind == "partial-temp":
                    temp.write_bytes(b'{"schema":1')
                else:
                    temp.write_bytes(manage_install._encode_marker(payload))
                archived, modified = manage_install._preserve_cross_volume_source(
                    prefix,
                    pending,
                    source,
                    expected_hash,
                    manage_install.LAUNCHER,
                )
                self.assertFalse(modified)
                self.assertTrue(archived.is_file())
                self.assertEqual(archived.read_bytes(), raw)
                self.assertFalse(source.exists())
                self.assertFalse(temp.exists())
                parsed = manage_install._parse_preserved_source_record(prefix, record)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed[1], expected_hash)

    def test_legacy_empty_formal_record_is_repaired_before_recovery(self):
        prefix = self.root / "legacy-empty-record-recovery"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        source = pending / manage_install.LAUNCHER
        source.parent.mkdir(parents=True)
        raw = b"legacy launcher matched by manifest\n"
        source.write_bytes(raw)
        record = pending / manage_install.PRESERVED_SOURCE_RECORD
        record.write_bytes(b"")
        modified: set[Path] = set()
        external: list[Path] = []
        preserved: list[Path] = []
        manage_install._reconcile_preserved_source_record(
            prefix,
            pending,
            modified,
            external,
            preserved,
            manage_install.digest(raw),
        )
        self.assertFalse(record.exists())
        self.assertEqual(source.read_bytes(), raw)
        self.assertFalse(modified)
        self.assertFalse(external)
        self.assertFalse(preserved)

        record.write_bytes(b'{"schema":1')
        source.write_bytes(b"edited source must remain protected\n")
        with self.assertRaisesRegex(manage_install.InstallError, "归档记录损坏"):
            manage_install._reconcile_preserved_source_record(
                prefix,
                pending,
                modified,
                external,
                preserved,
                manage_install.digest(raw),
            )
        self.assertTrue(record.is_file())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 安装启动器")
    def test_legacy_empty_formal_record_is_repaired_by_all_maintenance_actions(self):
        old_release = self.root / "legacy-record-old"
        with ZipFile(MACOS_FIXTURE) as archive:
            archive.extractall(old_release)

        for action in ("install", "update", "uninstall"):
            with self.subTest(action=action):
                self.prefix = self.root / f"legacy-record-{action}"
                self.manage("install", manager=old_release / "scripts/manage_install.py")
                old_files = manage_install.read_receipt(self.base / "receipt.json")
                old_launcher = self.launcher
                new_launcher = manage_install.launcher_bytes(self.prefix)
                new_files = dict(old_files)
                new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(
                    new_launcher
                )
                pending = self.base / manage_install.TRANSACTION
                saved_launcher = pending / manage_install.LAUNCHER
                saved_launcher.parent.mkdir(parents=True)
                old_launcher.rename(saved_launcher)
                old_launcher.write_bytes(new_launcher)
                old_launcher.chmod(0o755)
                journal = manage_install._Journal(
                    old_files=old_files,
                    new_files=new_files,
                )
                (pending / manage_install.JOURNAL).write_text(
                    json.dumps(journal.to_dict(), ensure_ascii=False),
                    encoding="utf-8",
                )
                record = pending / manage_install.PRESERVED_SOURCE_RECORD
                record.write_bytes(b"")

                resumed = self.manage(action, success=(action != "install"))
                self.assertIn("已恢复上次未完成", resumed.stdout)
                self.assertFalse(pending.exists())
                self.assertFalse(record.exists())
                if action == "install":
                    self.assertIn("安装目录已有文件", resumed.stderr)
                    self.manage("uninstall")
                elif action == "update":
                    self.assertIn("更新完成", resumed.stdout)
                    self.manage("uninstall")
                else:
                    self.assertIn("卸载完成", resumed.stdout)
                    self.assertFalse(old_launcher.exists())

    def test_preserved_source_record_fsync_failure_is_recoverable(self):
        prefix = self.root / "preserved-record-fsync"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        source = pending / manage_install.LAUNCHER
        source.parent.mkdir(parents=True)
        raw = b"launcher before record fsync failure\n"
        source.write_bytes(raw)
        expected_hash = manage_install.digest(raw)
        with patch.object(
            manage_install,
            "_fsync_dir_required",
            side_effect=manage_install.InstallError("injected record fsync failure"),
        ):
            with self.assertRaisesRegex(manage_install.InstallError, "record fsync"):
                manage_install._preserve_cross_volume_source(
                    prefix,
                    pending,
                    source,
                    expected_hash,
                    manage_install.LAUNCHER,
                )
        record = pending / manage_install.PRESERVED_SOURCE_RECORD
        self.assertTrue(record.is_file())
        self.assertTrue(source.is_file())
        self.assertIsNotNone(
            manage_install._parse_preserved_source_record(prefix, record)
        )
        archived, modified = manage_install._preserve_cross_volume_source(
            prefix,
            pending,
            source,
            expected_hash,
            manage_install.LAUNCHER,
        )
        self.assertFalse(modified)
        self.assertEqual(archived.read_bytes(), raw)

    def test_external_preserved_record_is_durable_before_move(self):
        prefix = self.root / "external-preserved-order"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        source = pending / manage_install.LAUNCHER
        source.parent.mkdir(parents=True)
        source.write_bytes(b"edited launcher\n")
        external_root = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'d' * 32}"
        )
        external = external_root / manage_install.LAUNCHER.name
        original_rename = manage_install.rename_exclusive

        def cross_volume_then_move(src, dst):
            src_path = Path(src)
            dst_path = Path(dst)
            if dst_path.is_relative_to(conflict_root):
                raise OSError(errno.EXDEV, "cross volume", str(src), None, str(dst))
            original_rename(src_path, dst_path)

        def plan_external_archive(pfx, src, rel, *, before_move=None):
            self.assertEqual(pfx, prefix)
            self.assertEqual(Path(src), source)
            external.parent.mkdir(parents=True, exist_ok=True)
            if before_move is not None:
                before_move(external)
            record = conflict_root / manage_install.EXTERNAL_PRESERVED_RECORD
            self.assertTrue(record.is_file())
            self.assertIn(str(external), json.loads(record.read_text()))
            original_rename(src, external)
            return external

        with patch.object(
            manage_install,
            "rename_exclusive",
            side_effect=cross_volume_then_move,
        ), patch.object(
            manage_install,
            "_archive_preserved_on_source_volume",
            side_effect=plan_external_archive,
        ):
            result = manage_install._archive_concurrent_capture(
                pending,
                source,
                manage_install.LAUNCHER,
                prefix=prefix,
            )
        self.assertEqual(result, external)
        self.assertFalse(source.exists())
        self.assertEqual(external.read_bytes(), b"edited launcher\n")

    def test_external_preserved_record_fsync_failure_leaves_source_movable(self):
        prefix = self.root / "external-record-fsync"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        archive_root = pending / ".preserved-concurrent-edit"
        archive_root.mkdir(parents=True)
        external = (
            prefix
            / "bin"
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'8' * 32}"
            / manage_install.LAUNCHER.name
        )
        with patch.object(
            manage_install,
            "_fsync_dir_required",
            side_effect=manage_install.InstallError("injected external fsync failure"),
        ):
            with self.assertRaisesRegex(manage_install.InstallError, "external fsync"):
                manage_install._record_external_preserved(archive_root, external)
        record = archive_root / manage_install.EXTERNAL_PRESERVED_RECORD
        self.assertFalse(record.exists())
        manage_install._record_external_preserved(archive_root, external)
        self.assertEqual(json.loads(record.read_text()), [str(external)])
        self.assertFalse(
            (archive_root / manage_install.EXTERNAL_PRESERVED_TEMP_RECORD).exists()
        )

    def test_external_preserved_partial_temp_is_rebuilt_before_move(self):
        prefix = self.root / "external-partial-temp"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        archive_root = pending / ".preserved-concurrent-edit"
        archive_root.mkdir(parents=True)
        temp = archive_root / manage_install.EXTERNAL_PRESERVED_TEMP_RECORD
        temp.write_bytes(b'["partial')
        external = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'9' * 32}"
            / manage_install.LAUNCHER.name
        )
        manage_install._record_external_preserved(archive_root, external)
        record = archive_root / manage_install.EXTERNAL_PRESERVED_RECORD
        self.assertEqual(json.loads(record.read_text()), [str(external)])
        self.assertFalse(temp.exists())

    def test_external_preserved_scan_recovers_unregistered_and_relocated_paths(self):
        prefix = self.root / "external-preserved-recovery"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        retired = (
            prefix
            / manage_install.BASE
            / f"{manage_install.CLEANUP_PREFIX}recovered-{'e' * 32}"
        )
        conflict = retired / ".preserved-concurrent-edit"
        conflict.mkdir(parents=True)
        external = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'f' * 32}"
            / manage_install.LAUNCHER.name
        )
        external.parent.mkdir(parents=True)
        external.write_bytes(b"external edit\n")
        self.assertIn(
            external,
            manage_install._read_external_preserved_records(prefix, retired),
        )

        old_path = pending / "bin" / manage_install.LAUNCHER.name
        new_path = retired / "bin" / manage_install.LAUNCHER.name
        new_path.parent.mkdir(parents=True, exist_ok=True)
        new_path.write_bytes(b"relocated edit\n")
        record = conflict / manage_install.EXTERNAL_PRESERVED_RECORD
        record.write_text(json.dumps([str(old_path)]), encoding="utf-8")
        self.assertIn(
            new_path,
            manage_install._read_external_preserved_records(prefix, retired),
        )
        current = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'a' * 32}"
            / manage_install.LAUNCHER.name
        )
        historical = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'b' * 32}"
            / manage_install.LAUNCHER.name
        )
        current.parent.mkdir(parents=True, exist_ok=True)
        historical.parent.mkdir(parents=True, exist_ok=True)
        current.write_bytes(b"current conflict edit\n")
        historical.write_bytes(b"resolved historical edit\n")
        unregistered = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'d' * 32}"
            / manage_install.LAUNCHER.name
        )
        unregistered.parent.mkdir(parents=True)
        unregistered.write_bytes(b"current unregistered edit\n")
        record.write_text(json.dumps([str(current)]), encoding="utf-8")
        historical_transaction = (
            manage_install.backup_directory(prefix)
            / f"{manage_install.PRESERVED_PREFIX}{'e' * 32}"
        )
        historical_record = (
            historical_transaction
            / ".preserved-concurrent-edit"
            / manage_install.EXTERNAL_PRESERVED_RECORD
        )
        historical_record.parent.mkdir(parents=True)
        historical_record.write_text(
            json.dumps([str(external), str(historical)]),
            encoding="utf-8",
        )
        recovered = manage_install._read_external_preserved_records(prefix, retired)
        self.assertEqual(set(recovered), {current, unregistered})
        self.assertNotIn(historical, recovered)
        outside = prefix.parent / "outside-launcher-edit"
        outside.write_bytes(b"must not be reported\n")
        record.write_text(
            json.dumps([str(prefix / ".." / outside.name)]),
            encoding="utf-8",
        )
        self.assertNotIn(
            outside,
            manage_install._read_external_preserved_records(prefix, retired),
        )

    def test_unindexed_external_archive_is_recorded_during_takeover(self):
        prefix = self.root / "external-takeover-registers"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        conflict_root.mkdir(parents=True)
        external = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'3' * 32}"
            / manage_install.LAUNCHER.name
        )
        external.parent.mkdir(parents=True)
        external.write_bytes(b"legacy unindexed external edit\n")
        concurrent: set[Path] = set()
        discovered: list[Path] = []

        manage_install._collect_preserved_concurrent_targets(
            prefix,
            pending,
            concurrent,
            discovered,
        )

        self.assertFalse(discovered)
        self.assertEqual(concurrent, {prefix / manage_install.LAUNCHER})
        record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_PRESERVED_RECORD
        )
        reported = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_REPORTED_RECORD
        )
        self.assertEqual(json.loads(record.read_text()), [str(external)])
        self.assertEqual(json.loads(reported.read_text()), [str(external)])
        self.assertNotIn(
            external,
            manage_install._read_external_preserved_records(prefix, pending),
        )

    def test_external_scan_separates_older_unattributed_history(self):
        prefix = self.root / "external-history-provenance"
        historical = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'8' * 32}"
            / manage_install.LAUNCHER.name
        )
        historical.parent.mkdir(parents=True)
        historical.write_bytes(b"older transaction edit\n")
        time.sleep(0.01)
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        conflict_root.mkdir(parents=True)
        time.sleep(0.01)
        current = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'9' * 32}"
            / manage_install.LAUNCHER.name
        )
        current.parent.mkdir(parents=True)
        current.write_bytes(b"current transaction edit\n")
        manage_install._record_external_preserved(conflict_root, current)
        historical_paths: list[Path] = []
        found = manage_install._read_external_preserved_records(
            prefix,
            pending,
            unattributed_historical=historical_paths,
        )
        self.assertEqual(found, [current])
        self.assertEqual(historical_paths, [historical])

        stderr = io.StringIO()
        with redirect_stderr(stderr):
            discovered: list[Path] = []
            concurrent: set[Path] = set()
            manage_install._collect_preserved_concurrent_targets(
                prefix,
                pending,
                concurrent,
                discovered,
            )
        self.assertEqual(discovered, [current])
        self.assertEqual(concurrent, {prefix / manage_install.LAUNCHER})
        self.assertIn(str(historical), stderr.getvalue())
        self.assertIn("不作为本轮编辑", stderr.getvalue())
        historical_record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_PRESERVED_RECORD
        )
        self.assertEqual(
            json.loads(historical_record.read_text()),
            [str(historical)],
        )
        next_historical: list[Path] = []
        next_found = manage_install._read_external_preserved_records(
            prefix,
            pending,
            unattributed_historical=next_historical,
        )
        self.assertEqual(next_found, [current])
        self.assertFalse(next_historical)

        retired = (
            (prefix / manage_install.BASE).parent
            / f"{manage_install.PRESERVED_PREFIX}{'a' * 32}"
        )
        pending.rename(retired)
        next_pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        next_conflict = next_pending / ".preserved-concurrent-edit"
        next_conflict.mkdir(parents=True)
        next_current = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'b' * 32}"
            / manage_install.LAUNCHER.name
        )
        next_current.parent.mkdir(parents=True)
        next_current.write_bytes(b"next transaction edit\n")
        manage_install._record_external_preserved(next_conflict, next_current)
        third_historical: list[Path] = []
        third_found = manage_install._read_external_preserved_records(
            prefix,
            next_pending,
            unattributed_historical=third_historical,
        )
        self.assertEqual(third_found, [next_current])
        self.assertFalse(third_historical)

    def test_external_scan_marks_timestamp_tie_as_unattributed_history(self):
        prefix = self.root / "external-history-timestamp-tie"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        conflict_root.mkdir(parents=True)
        candidate = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'1' * 32}"
            / manage_install.LAUNCHER.name
        )
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(b"coarse timestamp ambiguous edit\n")
        unattributed: list[Path] = []
        found = manage_install._read_external_preserved_records(
            prefix,
            pending,
            unattributed_historical=unattributed,
        )
        self.assertFalse(found)
        self.assertEqual(unattributed, [candidate])

        output = io.StringIO()
        with redirect_stderr(output):
            discovered: list[Path] = []
            manage_install._collect_preserved_concurrent_targets(
                prefix,
                pending,
                set(),
                discovered,
            )
        self.assertFalse(discovered)
        self.assertIn(str(candidate), output.getvalue())
        self.assertIn("不作为本轮编辑", output.getvalue())
        historical_record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_PRESERVED_RECORD
        )
        self.assertEqual(
            json.loads(historical_record.read_text()),
            [str(candidate)],
        )

        manage_install._record_external_preserved(conflict_root, candidate)
        explicit = manage_install._read_external_preserved_records(
            prefix,
            pending,
            unattributed_historical=[],
        )
        self.assertEqual(explicit, [candidate])

    def test_historical_notice_survives_index_sync_before_output(self):
        prefix = self.root / "historical-notice-crash"
        historical = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'2' * 32}"
            / manage_install.LAUNCHER.name
        )
        historical.parent.mkdir(parents=True)
        historical.write_bytes(b"edit whose path must be replayed\n")
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        conflict_root.mkdir(parents=True)
        real_record = manage_install._record_historical_external_preserved

        def interrupt_after_history_sync(root, path):
            real_record(root, path)
            raise KeyboardInterrupt

        with (
            patch.object(
                manage_install,
                "_record_historical_external_preserved",
                side_effect=interrupt_after_history_sync,
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            manage_install._collect_preserved_concurrent_targets(
                prefix,
                pending,
                set(),
                [],
            )

        historical_record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_PRESERVED_RECORD
        )
        pending_record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_PENDING_RECORD
        )
        reported_record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_REPORTED_RECORD
        )
        self.assertEqual(json.loads(historical_record.read_text()), [str(historical)])
        self.assertEqual(json.loads(pending_record.read_text()), [str(historical)])
        self.assertFalse(reported_record.exists())

        retry_output = io.StringIO()
        retry_concurrent: set[Path] = set()
        with redirect_stderr(retry_output):
            discovered: list[Path] = []
            manage_install._collect_preserved_concurrent_targets(
                prefix,
                pending,
                retry_concurrent,
                discovered,
            )
        self.assertFalse(discovered)
        self.assertIn(str(historical), retry_output.getvalue())
        self.assertEqual(json.loads(reported_record.read_text()), [str(historical)])
        self.assertEqual(json.loads(pending_record.read_text()), [])
        self.assertEqual(
            retry_concurrent,
            {prefix / manage_install.LAUNCHER},
        )

    def test_historical_notice_replay_handles_reported_record_before_pending_ack(self):
        prefix = self.root / "historical-notice-ack-crash"
        historical = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'4' * 32}"
            / manage_install.LAUNCHER.name
        )
        historical.parent.mkdir(parents=True)
        historical.write_bytes(b"reported-before-pending-ack edit\n")
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        conflict_root.mkdir(parents=True)
        real_remove = manage_install._remove_historical_external_pending

        with patch.object(
            manage_install,
            "_remove_historical_external_pending",
            side_effect=KeyboardInterrupt,
        ):
            with self.assertRaises(KeyboardInterrupt):
                with redirect_stderr(io.StringIO()):
                    manage_install._collect_preserved_concurrent_targets(
                        prefix,
                        pending,
                        set(),
                        [],
                    )

        pending_record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_PENDING_RECORD
        )
        reported_record = (
            conflict_root
            / manage_install.HISTORICAL_EXTERNAL_REPORTED_RECORD
        )
        self.assertEqual(json.loads(pending_record.read_text()), [str(historical)])
        self.assertEqual(json.loads(reported_record.read_text()), [str(historical)])

        retry_output = io.StringIO()
        retry_concurrent: set[Path] = set()
        with patch.object(
            manage_install,
            "_remove_historical_external_pending",
            side_effect=real_remove,
        ), redirect_stderr(retry_output):
            manage_install._collect_preserved_concurrent_targets(
                prefix,
                pending,
                retry_concurrent,
                [],
            )
        self.assertNotIn(str(historical), retry_output.getvalue())
        self.assertEqual(json.loads(pending_record.read_text()), [])
        self.assertEqual(
            retry_concurrent,
            {prefix / manage_install.LAUNCHER},
        )

    def test_historical_notice_accepts_user_renamed_archive(self):
        prefix = self.root / "historical-notice-renamed"
        historical = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'5' * 32}"
            / manage_install.LAUNCHER.name
        )
        historical.parent.mkdir(parents=True)
        historical.write_bytes(b"user renamed historical archive\n")
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        conflict_root.mkdir(parents=True)
        manage_install._record_historical_external_pending(
            conflict_root,
            historical,
        )
        manage_install._record_historical_external_preserved(
            conflict_root,
            historical,
        )
        relocated = historical.with_name("user-saved-copy")
        historical.rename(relocated)

        output = io.StringIO()
        concurrent: set[Path] = set()
        with redirect_stderr(output):
            manage_install._collect_preserved_concurrent_targets(
                prefix,
                pending,
                concurrent,
                [],
            )

        self.assertIn(str(historical), output.getvalue())
        self.assertIn("历史冲突归档已不在原位置，已记录该状态", output.getvalue())
        self.assertNotIn("先前已提示", output.getvalue())
        self.assertNotIn("视为用户已处理", output.getvalue())
        self.assertTrue(relocated.is_file())
        self.assertFalse(concurrent)
        self.assertEqual(
            json.loads(
                (
                    conflict_root
                    / manage_install.HISTORICAL_EXTERNAL_REPORTED_RECORD
                ).read_text()
            ),
            [str(historical)],
        )
        self.assertEqual(
            json.loads(
                (
                    conflict_root
                    / manage_install.HISTORICAL_EXTERNAL_PENDING_RECORD
                ).read_text()
            ),
            [],
        )

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 父目录符号链接")
    def test_historical_notice_rejects_missing_path_below_symlink_parent(self):
        prefix = self.root / "historical-notice-symlink"
        outside = self.root / "historical-notice-outside"
        outside.mkdir()
        link_parent = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'8' * 32}"
        )
        link_parent.parent.mkdir(parents=True)
        outside_target = outside / f"{manage_install.PRESERVED_PREFIX}{'8' * 32}"
        outside_target.mkdir()
        link_parent.symlink_to(outside_target, target_is_directory=True)
        historical = link_parent / manage_install.LAUNCHER.name
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        conflict_root.mkdir(parents=True)
        manage_install._record_historical_external_pending(
            conflict_root,
            historical,
        )
        manage_install._record_historical_external_preserved(
            conflict_root,
            historical,
        )

        with self.assertRaisesRegex(
            manage_install.InstallError,
            "不可读取或不安全",
        ):
            manage_install._collect_preserved_concurrent_targets(
                prefix,
                pending,
                set(),
                [],
            )
        self.assertEqual(
            json.loads(
                (
                    conflict_root
                    / manage_install.HISTORICAL_EXTERNAL_PENDING_RECORD
                ).read_text()
            ),
            [str(historical)],
        )

    def test_conflict_delivery_replays_after_transaction_retirement(self):
        prefix = self.root / "retired-conflict-delivery"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        internal = conflict_root / manage_install.LAUNCHER
        internal.parent.mkdir(parents=True)
        internal.write_bytes(b"internal current edit\n")
        external = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'6' * 32}"
            / manage_install.LAUNCHER.name
        )
        external.parent.mkdir(parents=True)
        external.write_bytes(b"external current edit\n")
        staged = manage_install._stage_conflict_delivery(
            prefix,
            pending,
            [internal, external],
        )
        self.assertEqual(len(staged), 2)
        before_retire_output = io.StringIO()
        with redirect_stderr(before_retire_output):
            manage_install._replay_conflict_deliveries(prefix)
        self.assertEqual(before_retire_output.getvalue(), "")
        self.assertTrue(
            (
                prefix
                / manage_install.BASE
                / manage_install.PRESERVED_DIR
                / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
            ).is_file()
        )

        retained = (
            (prefix / manage_install.BASE).parent
            / f"{manage_install.PRESERVED_PREFIX}{'7' * 32}"
        )
        retained.parent.mkdir(parents=True, exist_ok=True)
        pending.rename(retained)
        relocated_internal = retained / ".preserved-concurrent-edit" / manage_install.LAUNCHER

        output = io.StringIO()
        with redirect_stderr(output):
            manage_install._replay_conflict_deliveries(prefix)
        rendered = output.getvalue()
        self.assertIn(str(external), rendered)
        self.assertIn(str(relocated_internal), rendered)
        self.assertEqual(relocated_internal.read_bytes(), b"internal current edit\n")
        self.assertEqual(external.read_bytes(), b"external current edit\n")
        delivery_root = prefix / manage_install.BASE / manage_install.PRESERVED_DIR
        self.assertFalse(
            (delivery_root / manage_install.CONFLICT_DELIVERY_PENDING_RECORD).exists()
        )
        self.assertFalse(
            (delivery_root / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD).exists()
        )

    def test_conflict_delivery_crash_after_reported_delete_replays_pending(self):
        prefix = self.root / "conflict-delivery-reported-crash"
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        source = pending / ".preserved-concurrent-edit" / manage_install.LAUNCHER
        source.parent.mkdir(parents=True)
        source.write_bytes(b"delivery crash replay edit\n")
        staged = manage_install._stage_conflict_delivery(
            prefix,
            pending,
            [source],
        )
        self.assertEqual(len(staged), 1)
        retired = (
            (prefix / manage_install.BASE).parent
            / f"{manage_install.PRESERVED_PREFIX}{'d' * 32}"
        )
        retired.parent.mkdir(parents=True, exist_ok=True)
        pending.rename(retired)
        relocated = (
            retired
            / ".preserved-concurrent-edit"
            / manage_install.LAUNCHER
        )
        real_unlink = manage_install._unlink_verified_regular_file
        pending_record = (
            prefix
            / manage_install.BASE
            / manage_install.PRESERVED_DIR
            / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
        )
        reported_record = (
            prefix
            / manage_install.BASE
            / manage_install.PRESERVED_DIR
            / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD
        )

        def crash_before_pending_ack(path, root):
            real_unlink(path, root)
            if Path(path) == reported_record:
                raise KeyboardInterrupt

        first_output = io.StringIO()
        with (
            patch.object(
                manage_install,
                "_unlink_verified_regular_file",
                side_effect=crash_before_pending_ack,
            ),
            redirect_stderr(first_output),
            self.assertRaises(KeyboardInterrupt),
        ):
            manage_install._replay_conflict_deliveries(prefix)
        self.assertIn(str(relocated), first_output.getvalue())
        self.assertTrue(pending_record.is_file())
        self.assertFalse(reported_record.exists())

        retry_output = io.StringIO()
        with redirect_stderr(retry_output):
            manage_install._replay_conflict_deliveries(prefix)
        self.assertIn(str(relocated), retry_output.getvalue())
        self.assertFalse(pending_record.exists())
        self.assertFalse(reported_record.exists())

    def test_conflict_delivery_orphan_reported_record_is_cleared(self):
        prefix = self.root / "conflict-delivery-orphan-reported"
        source = (
            prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'e' * 32}"
            / manage_install.LAUNCHER.name
        )
        source.parent.mkdir(parents=True)
        source.write_bytes(b"orphan reported record edit\n")
        (prefix / manage_install.BASE).mkdir(parents=True, exist_ok=True)
        entry = {
            "path": str(source),
            "relative": None,
            "hash": manage_install.digest(source.read_bytes()),
        }
        manage_install._write_conflict_delivery_entries(
            prefix,
            manage_install.CONFLICT_DELIVERY_REPORTED_RECORD,
            manage_install.CONFLICT_DELIVERY_REPORTED_TEMP_RECORD,
            [entry],
            "冲突已提示记录",
        )
        pending_directory = (
            prefix
            / manage_install.BASE
            / manage_install.PRESERVED_DIR
            / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
        )
        reported_directory = (
            prefix
            / manage_install.BASE
            / manage_install.PRESERVED_DIR
            / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD
        )
        self.assertFalse(pending_directory.exists())
        self.assertTrue(reported_directory.is_file())

        manage_install._replay_conflict_deliveries(prefix)
        self.assertFalse(reported_directory.exists())

    def test_conflict_delivery_active_transaction_preserves_pending_but_clears_orphan_reported(self):
        prefix = self.root / "conflict-delivery-active-orphan"
        active = prefix / manage_install.BASE / manage_install.TRANSACTION
        active.mkdir(parents=True)
        delivery_root = prefix / manage_install.BASE / manage_install.PRESERVED_DIR
        delivery_root.mkdir(parents=True, exist_ok=True)
        reported = delivery_root / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD
        manage_install._write_conflict_delivery_entries(
            prefix,
            manage_install.CONFLICT_DELIVERY_REPORTED_RECORD,
            manage_install.CONFLICT_DELIVERY_REPORTED_TEMP_RECORD,
            [{
                "path": str(prefix / "old"),
                "relative": None,
                "hash": "a" * 64,
            }],
            "冲突已提示记录",
        )
        manage_install._replay_conflict_deliveries(prefix)
        self.assertFalse(reported.exists())

        pending = delivery_root / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
        manage_install._write_conflict_delivery_entries(
            prefix,
            manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
            manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
            [{
                "path": str(prefix / "new"),
                "relative": None,
                "hash": "b" * 64,
            }],
            "冲突待提示记录",
        )
        manage_install._replay_conflict_deliveries(prefix)
        self.assertTrue(pending.is_file())

    def test_conflict_delivery_empty_pending_clears_both_records(self):
        prefix = self.root / "conflict-delivery-empty-pending"
        (prefix / manage_install.BASE).mkdir(parents=True)
        manage_install._write_conflict_delivery_entries(
            prefix,
            manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
            manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
            [],
            "冲突待提示记录",
        )
        manage_install._write_conflict_delivery_entries(
            prefix,
            manage_install.CONFLICT_DELIVERY_REPORTED_RECORD,
            manage_install.CONFLICT_DELIVERY_REPORTED_TEMP_RECORD,
            [{
                "path": str(prefix / "old"),
                "relative": None,
                "hash": "c" * 64,
            }],
            "冲突已提示记录",
        )
        delivery_root = prefix / manage_install.BASE / manage_install.PRESERVED_DIR
        manage_install._replay_conflict_deliveries(prefix)
        self.assertFalse(
            (delivery_root / manage_install.CONFLICT_DELIVERY_PENDING_RECORD).exists()
        )
        self.assertFalse(
            (delivery_root / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD).exists()
        )

    def test_conflict_delivery_finds_windows_backup_retained_root(self):
        prefix = self.root / "win-conflict-locator"
        old_base = manage_install.BASE
        try:
            manage_install.BASE = Path()
            pending = prefix / manage_install.TRANSACTION
            conflict_root = pending / ".preserved-concurrent-edit"
            internal = conflict_root / manage_install.LAUNCHER
            internal.parent.mkdir(parents=True)
            internal.write_bytes(b"windows current edit\n")
            external = (
                prefix
                / manage_install.LAUNCHER.parent
                / manage_install.BIN_BACKUPS_DIR
                / f"{manage_install.PRESERVED_PREFIX}{'a' * 32}"
                / manage_install.LAUNCHER.name
            )
            external.parent.mkdir(parents=True)
            external.write_bytes(b"windows external edit\n")
            staged = manage_install._stage_conflict_delivery(
                prefix,
                pending,
                [internal, external],
            )
            self.assertEqual(len(staged), 2)
            retained = (
                prefix
                / manage_install.BACKUPS
                / f"{manage_install.PRESERVED_PREFIX}{'b' * 32}"
            )
            retained.parent.mkdir(parents=True)
            pending.rename(retained)

            output = io.StringIO()
            with redirect_stderr(output):
                manage_install._replay_conflict_deliveries(prefix)
            rendered = output.getvalue()
            relocated = retained / ".preserved-concurrent-edit" / manage_install.LAUNCHER
            self.assertIn(str(relocated), rendered)
            self.assertIn(str(external), rendered)
            self.assertEqual(relocated.read_bytes(), b"windows current edit\n")
        finally:
            manage_install.BASE = old_base

    def _retire_conflict_round(self, prefix, transaction_id, root_char, payload):
        pending = prefix / manage_install.BASE / manage_install.TRANSACTION
        internal = pending / ".preserved-concurrent-edit" / manage_install.LAUNCHER
        internal.parent.mkdir(parents=True)
        internal.write_bytes(payload)
        manage_install._stage_conflict_delivery(
            prefix,
            pending,
            [internal],
            transaction_id=transaction_id,
        )
        retained = (prefix / manage_install.BASE).parent / (
            f"{manage_install.PRESERVED_PREFIX}{root_char * 32}"
        )
        retained.parent.mkdir(parents=True, exist_ok=True)
        # Retirement binds the destination before the rename can be interrupted.
        manage_install._bind_conflict_delivery_destination(prefix, retained, transaction_id)
        pending.rename(retained)
        return retained / ".preserved-concurrent-edit" / manage_install.LAUNCHER

    def _replay_conflict_output(self, prefix):
        output = io.StringIO()
        with redirect_stderr(output):
            manage_install._replay_conflict_deliveries(prefix)
        return output.getvalue()

    def test_conflict_delivery_binds_transaction_and_ignores_historical_same_hash_copies(self):
        payload = b"same relative path and same digest\n"

        def two_rounds(name):
            prefix = self.root / name
            first = self._retire_conflict_round(prefix, "a" * 32, "1", payload)
            self.assertIn(str(first), self._replay_conflict_output(prefix))
            record = (
                prefix
                / manage_install.BASE
                / manage_install.PRESERVED_DIR
                / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
            )
            self.assertFalse(record.exists())
            # Interrupted right after the second retirement rename; nothing replayed yet.
            second = self._retire_conflict_round(prefix, "b" * 32, "2", payload)
            self.assertTrue(record.is_file())
            return prefix, first, second, record

        with self.subTest(case="round two unchanged"):
            prefix, first, second, record = two_rounds("bind-unchanged")
            rendered = self._replay_conflict_output(prefix)
            self.assertIn(str(second), rendered)
            self.assertNotIn(str(first), rendered)
            self.assertFalse(record.exists())

        with self.subTest(case="round two edited after retirement"):
            prefix, first, second, record = two_rounds("bind-modified")
            second.write_bytes(b"edited after the retirement rename\n")
            rendered = self._replay_conflict_output(prefix)
            self.assertIn("内容较登记时已变化", rendered)
            self.assertIn(str(second), rendered)
            self.assertNotIn(str(first), rendered)
            self.assertTrue(record.is_file())
            self.assertEqual(first.read_bytes(), payload)
            # The record is retried and keeps reporting the current round only.
            again = self._replay_conflict_output(prefix)
            self.assertIn(str(second), again)
            self.assertNotIn(str(first), again)
            self.assertTrue(record.is_file())

        with self.subTest(case="round two removed"):
            prefix, first, second, record = two_rounds("bind-missing")
            shutil.rmtree(second.parents[2])
            rendered = self._replay_conflict_output(prefix)
            self.assertIn("未找到匹配副本", rendered)
            self.assertNotIn(str(first), rendered)
            self.assertTrue(record.is_file())

        with self.subTest(case="legacy schema two matching copies stays unresolved"):
            prefix = self.root / "bind-legacy"
            (prefix / manage_install.BASE).mkdir(parents=True)
            copies = []
            for char in "12":
                copy = (
                    (prefix / manage_install.BASE).parent
                    / f"{manage_install.PRESERVED_PREFIX}{char * 32}"
                    / ".preserved-concurrent-edit"
                    / manage_install.LAUNCHER
                )
                copy.parent.mkdir(parents=True)
                copy.write_bytes(payload)
                copies.append(copy)
            manage_install._write_conflict_delivery_entries(
                prefix,
                manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                [
                    {
                        "path": str(
                            prefix
                            / manage_install.BASE
                            / manage_install.TRANSACTION
                            / ".preserved-concurrent-edit"
                            / manage_install.LAUNCHER
                        ),
                        "relative": ".preserved-concurrent-edit/bin/今日运势",
                        "hash": manage_install.digest(payload),
                    }
                ],
                "冲突待提示记录",
            )
            record = (
                prefix
                / manage_install.BASE
                / manage_install.PRESERVED_DIR
                / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
            )
            self.assertEqual(json.loads(record.read_text(encoding="utf-8"))["schema"], 1)
            rendered = self._replay_conflict_output(prefix)
            self.assertIn("存在多个候选冲突归档", rendered)
            for copy in copies:
                self.assertIn(str(copy), rendered)
            self.assertTrue(record.is_file())

        for legacy_variant in ("current_edited", "current_file_missing"):
            for action in ("install", "update", "uninstall"):
                with self.subTest(case="legacy_only_historical_matches", variant=legacy_variant, action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"legacy-hist-{legacy_variant}-{action}"
                    )
                    self.install_previous_release()
                    historical = (
                        self.base.parent
                        / f"{manage_install.PRESERVED_PREFIX}{'1' * 32}"
                        / ".preserved-concurrent-edit"
                        / "app/main.py"
                    )
                    historical.parent.mkdir(parents=True)
                    historical.write_bytes(payload)
                    current_dir = (
                        self.base.parent
                        / f"{manage_install.PRESERVED_PREFIX}{'2' * 32}"
                        / ".preserved-concurrent-edit"
                    )
                    current_file = current_dir / "app/main.py"
                    if legacy_variant == "current_edited":
                        current_file.parent.mkdir(parents=True)
                        current_file.write_bytes(b"edited current round archive\n")
                    else:
                        current_dir.mkdir(parents=True)
                    manage_install._write_conflict_delivery_entries(
                        self.prefix,
                        manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                        manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                        [
                            {
                                "path": str(
                                    self.base
                                    / manage_install.TRANSACTION
                                    / ".preserved-concurrent-edit"
                                    / "app/main.py"
                                ),
                                "relative": ".preserved-concurrent-edit/app/main.py",
                                "hash": manage_install.digest(payload),
                            }
                        ],
                        "冲突待提示记录",
                    )
                    record = (
                        self.base
                        / manage_install.PRESERVED_DIR
                        / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    )
                    self.launcher.write_bytes(self.launcher.read_bytes() + b"\n# keep install exit 1\n")
                    res = self.manage(action, success=False)
                    self.assertIn("存在多个候选冲突归档", res.stderr)
                    self.assertIn(str(historical), res.stderr)
                    self.assertIn(
                        str(current_file if legacy_variant == "current_edited" else current_dir),
                        res.stderr,
                    )
                    self.assertTrue(record.is_file())
                    self.assertEqual(historical.read_bytes(), payload)

        with self.subTest(case="legacy schema 1 ignores schema 2 marked historical root"):
            prefix = self.root / "legacy-ignores-v2"
            (prefix / manage_install.BASE).mkdir(parents=True)
            v2_hist = self._retire_conflict_round(prefix, "e" * 32, "3", payload)
            self._replay_conflict_output(prefix)
            manage_install._write_conflict_delivery_entries(
                prefix,
                manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                [
                    {
                        "path": str(
                            prefix
                            / manage_install.BASE
                            / manage_install.TRANSACTION
                            / ".preserved-concurrent-edit"
                            / manage_install.LAUNCHER
                        ),
                        "relative": ".preserved-concurrent-edit/bin/今日运势",
                        "hash": manage_install.digest(payload),
                    }
                ],
                "冲突待提示记录",
            )
            record = (
                prefix
                / manage_install.BASE
                / manage_install.PRESERVED_DIR
                / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
            )
            rendered = self._replay_conflict_output(prefix)
            self.assertIn("未找到匹配副本", rendered)
            self.assertNotIn(str(v2_hist), rendered)
            self.assertTrue(record.is_file())

        with self.subTest(case="legacy schema 1 single round reports unverified candidate without closing"):
            prefix = self.root / "legacy-single"
            (prefix / manage_install.BASE).mkdir(parents=True)
            only = (
                (prefix / manage_install.BASE).parent
                / f"{manage_install.PRESERVED_PREFIX}{'4' * 32}"
                / ".preserved-concurrent-edit"
                / manage_install.LAUNCHER
            )
            only.parent.mkdir(parents=True)
            only.write_bytes(payload)
            manage_install._write_conflict_delivery_entries(
                prefix,
                manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                [
                    {
                        "path": str(
                            prefix
                            / manage_install.BASE
                            / manage_install.TRANSACTION
                            / ".preserved-concurrent-edit"
                            / manage_install.LAUNCHER
                        ),
                        "relative": ".preserved-concurrent-edit/bin/今日运势",
                        "hash": manage_install.digest(payload),
                    }
                ],
                "冲突待提示记录",
            )
            delivery_dir = prefix / manage_install.BASE / manage_install.PRESERVED_DIR
            record = delivery_dir / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
            reported_record = delivery_dir / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD
            rendered = self._replay_conflict_output(prefix)
            self.assertIn("找到内容相符的旧格式副本，无法确认所属轮次", rendered)
            self.assertIn(str(only), rendered)
            self.assertNotIn("本轮冲突的相关副本已保留至", rendered)
            self.assertTrue(record.is_file())
            self.assertTrue(reported_record.is_file())
            second_rendered = self._replay_conflict_output(prefix)
            self.assertNotIn(str(only), second_rendered)
            self.assertTrue(record.is_file())
            only.write_bytes(b"modified legacy single copy\n")
            changed_rendered = self._replay_conflict_output(prefix)
            self.assertIn("发现旧格式候选，内容与登记摘要不符，无法确认所属轮次", changed_rendered)
            self.assertIn(str(only), changed_rendered)
            self.assertNotIn("本轮", changed_rendered)
            self.assertNotIn("内容较登记时已变化", changed_rendered)
            self.assertNotIn("恢复目录附带文件", changed_rendered)
            self.assertTrue(record.is_file())
            changed_again = self._replay_conflict_output(prefix)
            self.assertNotIn(str(only), changed_again)
            self.assertTrue(record.is_file())
            only.write_bytes(b"second modified legacy single copy\n")
            changed_third = self._replay_conflict_output(prefix)
            self.assertIn("发现旧格式候选，内容与登记摘要不符，无法确认所属轮次", changed_third)
            self.assertIn(str(only), changed_third)
            self.assertTrue(record.is_file())

        for legacy_move in ("renamed_root", "moved_outside", "renamed_and_edited"):
            for action in ("install", "update", "uninstall"):
                with self.subTest(case=f"legacy_{legacy_move}", action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"legacy-{legacy_move}-{action}"
                    )
                    self.install_previous_release()
                    historical = (
                        self.base.parent
                        / f"{manage_install.PRESERVED_PREFIX}{'1' * 32}"
                        / ".preserved-concurrent-edit"
                        / "app/main.py"
                    )
                    historical.parent.mkdir(parents=True)
                    historical.write_bytes(payload)
                    current_root = (
                        self.base.parent / f"{manage_install.PRESERVED_PREFIX}{'2' * 32}"
                    )
                    current_file = current_root / ".preserved-concurrent-edit/app/main.py"
                    current_file.parent.mkdir(parents=True)
                    current_file.write_bytes(payload)
                    if legacy_move == "renamed_root":
                        relocated = self.base.parent / "用户另存的归档"
                    elif legacy_move == "moved_outside":
                        relocated = self.root / f"outside-legacy-{action}"
                    else:
                        relocated = self.base.parent / "用户另存并编辑的归档"
                    current_root.rename(relocated)
                    moved_file = relocated / ".preserved-concurrent-edit/app/main.py"
                    if legacy_move == "renamed_and_edited":
                        moved_file.write_bytes(b"edited after user renamed folder\n")
                    manage_install._write_conflict_delivery_entries(
                        self.prefix,
                        manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                        manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                        [
                            {
                                "path": str(
                                    self.base
                                    / manage_install.TRANSACTION
                                    / ".preserved-concurrent-edit/app/main.py"
                                ),
                                "relative": ".preserved-concurrent-edit/app/main.py",
                                "hash": manage_install.digest(payload),
                            }
                        ],
                        "冲突待提示记录",
                    )
                    record = (
                        self.base
                        / manage_install.PRESERVED_DIR
                        / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    )
                    self.launcher.write_bytes(self.launcher.read_bytes() + b"\n# keep exit 1\n")
                    res = self.manage(action, success=False)
                    self.assertIn("找到内容相符的旧格式副本，无法确认所属轮次", res.stderr)
                    self.assertIn(str(historical), res.stderr)
                    self.assertNotIn("本轮冲突的相关副本已保留至", res.stderr)
                    self.assertTrue(record.is_file())
                    self.assertEqual(historical.read_bytes(), payload)
                    self.assertEqual(
                        moved_file.read_bytes(),
                        b"edited after user renamed folder\n"
                        if legacy_move == "renamed_and_edited"
                        else payload,
                    )
                    res_again = self.manage(action, success=False)
                    self.assertNotIn(str(historical), res_again.stderr)
                    self.assertTrue(record.is_file())

        historical_payload = b"different historical round content\n"
        for first_action in ("install", "update", "uninstall"):
            with self.subTest(case="legacy_old_changed", first_action=first_action):
                self.prefix = manage_install.prefix_path(
                    self.root / f"legacy-old-changed-{first_action}"
                )
                self.install_previous_release()
                historical = (
                    self.base.parent
                    / f"{manage_install.PRESERVED_PREFIX}{'1' * 32}"
                    / ".preserved-concurrent-edit"
                    / "app/main.py"
                )
                historical.parent.mkdir(parents=True)
                historical.write_bytes(historical_payload)
                current_root = (
                    self.base.parent / f"{manage_install.PRESERVED_PREFIX}{'2' * 32}"
                )
                current_file = current_root / ".preserved-concurrent-edit/app/main.py"
                current_file.parent.mkdir(parents=True)
                current_file.write_bytes(payload)
                relocated = self.base.parent / "用户另存的归档"
                current_root.rename(relocated)
                moved_file = relocated / ".preserved-concurrent-edit/app/main.py"
                manage_install._write_conflict_delivery_entries(
                    self.prefix,
                    manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                    manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                    [
                        {
                            "path": str(
                                self.base
                                / manage_install.TRANSACTION
                                / ".preserved-concurrent-edit/app/main.py"
                            ),
                            "relative": ".preserved-concurrent-edit/app/main.py",
                            "hash": manage_install.digest(payload),
                        }
                    ],
                    "冲突待提示记录",
                )
                record = (
                    self.base
                    / manage_install.PRESERVED_DIR
                    / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                )
                reported_record = (
                    self.base
                    / manage_install.PRESERVED_DIR
                    / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD
                )
                self.launcher.write_bytes(self.launcher.read_bytes() + b"\n# keep exit 1\n")
                retry_order = [
                    first_action,
                    *(act for act in ("install", "update", "uninstall") if act != first_action),
                ]
                first_res = self.manage(retry_order[0], success=False)
                self.assertIn("发现旧格式候选，内容与登记摘要不符，无法确认所属轮次", first_res.stderr)
                self.assertIn(str(historical), first_res.stderr)
                self.assertNotIn("本轮", first_res.stderr)
                self.assertNotIn("内容较登记时已变化", first_res.stderr)
                self.assertNotIn("恢复目录附带文件", first_res.stderr)
                self.assertTrue(record.is_file())
                self.assertTrue(reported_record.is_file())
                reported_data = manage_install.read_json(reported_record, "冲突已提示记录")
                self.assertEqual(
                    reported_data["entries"][0]["hash"],
                    manage_install.digest(historical_payload),
                )
                self.assertEqual(historical.read_bytes(), historical_payload)
                self.assertEqual(moved_file.read_bytes(), payload)

                for repeat_action in retry_order[1:]:
                    repeat_res = self.manage(repeat_action, success=False)
                    self.assertNotIn(str(historical), repeat_res.stderr)
                    self.assertNotIn("发现旧格式候选", repeat_res.stderr)
                    self.assertTrue(record.is_file())
                    self.assertEqual(historical.read_bytes(), historical_payload)
                    self.assertEqual(moved_file.read_bytes(), payload)

                updated_historical = b"historical edited again\n"
                historical.write_bytes(updated_historical)
                changed_again = self.manage(first_action, success=False)
                self.assertIn("发现旧格式候选，内容与登记摘要不符，无法确认所属轮次", changed_again.stderr)
                self.assertIn(str(historical), changed_again.stderr)
                self.assertNotIn("本轮", changed_again.stderr)
                self.assertTrue(record.is_file())

        for mode in ("edited", "unchanged", "removed"):
            for action in ("install", "update", "uninstall"):
                with self.subTest(case="reoccupied_bound_root", mode=mode, action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"reoccupied-{mode}-{action}"
                    )
                    self.install_previous_release()
                    bound_file = self._retire_conflict_round(self.prefix, "f" * 32, "5", payload)
                    bound_root = bound_file.parents[2]
                    relocated_root = bound_root.with_name(
                        f"{manage_install.PRESERVED_PREFIX}{'6' * 32}"
                    )
                    bound_root.rename(relocated_root)
                    moved_file = relocated_root / ".preserved-concurrent-edit" / manage_install.LAUNCHER
                    # Occupy the originally bound directory name with an unmarked historical dir.
                    unmarked = bound_root / ".preserved-concurrent-edit" / manage_install.LAUNCHER
                    unmarked.parent.mkdir(parents=True)
                    unmarked.write_bytes(payload)
                    if mode == "edited":
                        moved_file.write_bytes(b"edited in relocated schema-2 root\n")
                    elif mode == "removed":
                        shutil.rmtree(relocated_root)

                    self.launcher.write_bytes(self.launcher.read_bytes() + b"\n# keep install exit 1\n")
                    record = (
                        self.base
                        / manage_install.PRESERVED_DIR
                        / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    )
                    res = self.manage(action, success=False)
                    if mode == "edited":
                        self.assertNotIn(str(unmarked), res.stderr)
                        self.assertIn("内容较登记时已变化", res.stderr)
                        self.assertIn(str(moved_file), res.stderr)
                        self.assertTrue(record.is_file())
                    elif mode == "unchanged":
                        self.assertNotIn(str(unmarked), res.stderr)
                        self.assertIn(str(moved_file), res.stderr)
                        self.assertFalse(record.exists())
                    else:
                        self.assertIn("未找到匹配副本", res.stderr)
                        self.assertNotIn("已保留至", res.stderr)
                        self.assertNotIn("相关副本", res.stderr)
                        self.assertTrue(record.is_file())

    def test_conflict_delivery_single_read_prevents_role_hash_mismatch(self):
        for timing in ("before_stage_read", "after_stage_read"):
            for action in ("install", "update", "uninstall"):
                with self.subTest(late_fd_timing=timing, action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"single-read-{timing}-{action}"
                    )
                    self.install_previous_release()
                    old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
                    live_main = self.base / "app/main.py"
                    original_main = live_main.read_bytes()
                    new_files = dict(old_files)
                    new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(b"new launcher\n")

                    pending = self.base / manage_install.TRANSACTION
                    archived_main = pending / ".preserved-concurrent-edit/app/main.py"
                    archived_main.parent.mkdir(parents=True)
                    archived_main.write_bytes(original_main)
                    self.launcher.write_bytes(self.launcher.read_bytes() + b"\n# live launcher edit\n")
                    journal = manage_install._Journal(
                        old_files=old_files,
                        new_files=new_files,
                        backup_id="1" * 32,
                    )
                    held_fd = os.open(archived_main, os.O_RDWR)
                    appended = original_main + b"\n# late open-fd append\n"
                    real_stage = manage_install._stage_conflict_delivery

                    def stage_with_race(
                        p_prefix,
                        p_pending,
                        paths,
                        *,
                        transaction_id=None,
                        metadata=None,
                        old_files=None,
                        live_paths=None,
                    ):
                        if timing == "before_stage_read":
                            os.lseek(held_fd, 0, os.SEEK_SET)
                            os.write(held_fd, appended)
                            os.fsync(held_fd)
                        entries = real_stage(
                            p_prefix,
                            p_pending,
                            paths,
                            transaction_id=transaction_id,
                            metadata=metadata,
                            old_files=old_files,
                            live_paths=live_paths,
                        )
                        if timing == "after_stage_read":
                            os.lseek(held_fd, 0, os.SEEK_SET)
                            os.write(held_fd, appended)
                            os.fsync(held_fd)
                        return entries

                    def stop_after_retire(*args, **kwargs):
                        manage_install.retire_change.__wrapped__(*args, **kwargs) if hasattr(
                            manage_install.retire_change, "__wrapped__"
                        ) else None

                    real_retire = manage_install.retire_change

                    def retire_and_crash(*args, **kwargs):
                        real_retire(*args, **kwargs)
                        raise KeyboardInterrupt

                    try:
                        with (
                            patch.object(manage_install, "_stage_conflict_delivery", side_effect=stage_with_race),
                            patch.object(manage_install, "retire_change", side_effect=retire_and_crash),
                            redirect_stderr(io.StringIO()),
                            self.assertRaises(KeyboardInterrupt),
                        ):
                            manage_install._raise_recovered_concurrent_abort(
                                self.prefix,
                                pending,
                                journal=journal,
                                old_files=old_files,
                                new_files=new_files,
                                concurrent_modified={self.launcher, live_main},
                            )
                    finally:
                        os.close(held_fd)

                    entries = manage_install._read_conflict_delivery_entries(
                        self.prefix,
                        manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                        "冲突待提示记录",
                    )
                    main_entries = [
                        item for item in entries if item.get("relative") == ".preserved-concurrent-edit/app/main.py"
                    ]
                    self.assertEqual(len(main_entries), 1)
                    if timing == "before_stage_read":
                        self.assertEqual(main_entries[0]["role"], "preserved_edit")
                        self.assertEqual(main_entries[0]["hash"], manage_install.digest(appended))
                    else:
                        self.assertEqual(main_entries[0]["role"], "original_reference")
                        self.assertEqual(main_entries[0]["hash"], manage_install.digest(original_main))

                    record = (
                        self.base
                        / manage_install.PRESERVED_DIR
                        / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    )
                    res = self.manage(action, success=False)
                    self.assertNotIn("未被修改", res.stderr)
                    if timing == "before_stage_read":
                        self.assertIn("本轮冲突的归档编辑已保留至：", res.stderr)
                        self.assertFalse(record.exists())
                    else:
                        self.assertIn("内容较登记时已变化", res.stderr)
                        self.assertTrue(record.is_file())

        with self.subTest(case="live launcher race and inconsistent record guard"):
            self.prefix = manage_install.prefix_path(self.root / "single-read-live-and-guard")
            self.install_previous_release()
            old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
            live_original = self.launcher.read_bytes()
            live_appended = live_original + b"\n# live fd race\n"
            new_files = dict(old_files)
            new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(b"new launcher\n")
            pending = self.base / manage_install.TRANSACTION
            archived = pending / ".preserved-concurrent-edit" / manage_install.LAUNCHER
            archived.parent.mkdir(parents=True)
            archived.write_bytes(live_original + b"\n# archived\n")
            fd = os.open(self.launcher, os.O_RDWR)
            real_stage = manage_install._stage_conflict_delivery

            def race_live(*args, **kwargs):
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, live_appended)
                os.fsync(fd)
                return real_stage(*args, **kwargs)

            real_retire = manage_install.retire_change

            def stop_retire(*args, **kwargs):
                real_retire(*args, **kwargs)
                raise KeyboardInterrupt

            try:
                with (
                    patch.object(manage_install, "_stage_conflict_delivery", side_effect=race_live),
                    patch.object(manage_install, "retire_change", side_effect=stop_retire),
                    redirect_stderr(io.StringIO()),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    manage_install._raise_recovered_concurrent_abort(
                        self.prefix,
                        pending,
                        journal=manage_install._Journal(old_files=old_files, new_files=new_files, backup_id="2" * 32),
                        old_files=old_files,
                        new_files=new_files,
                        concurrent_modified={self.launcher},
                    )
            finally:
                os.close(fd)
            entries = manage_install._read_conflict_delivery_entries(
                self.prefix,
                manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                "冲突待提示记录",
            )
            live_entries = [e for e in entries if e.get("path") == str(self.launcher)]
            self.assertEqual(live_entries[0]["role"], "current_edit")
            res = self.manage("update", success=False)
            self.assertIn("本轮冲突的现行受管文件编辑位于：", res.stderr)
            self.assertNotIn("内容与原清单一致", res.stderr)

            # Inconsistent pre-existing record on disk cannot falsely claim unchanged reference.
            forging_root = (
                self.base.parent / f"{manage_install.PRESERVED_PREFIX}{'7' * 32}"
            )
            forged_file = forging_root / ".preserved-concurrent-edit" / manage_install.LAUNCHER
            forged_file.parent.mkdir(parents=True)
            forged_file.write_bytes(b"edited content\n")
            manage_install._ensure_conflict_transaction_id(
                forging_root, write_marker=True, preferred="8" * 32
            )
            manage_install._write_conflict_delivery_entries(
                self.prefix,
                manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                [
                    {
                        "path": str(self.base / manage_install.TRANSACTION / ".preserved-concurrent-edit" / manage_install.LAUNCHER),
                        "relative": ".preserved-concurrent-edit/bin/今日运势",
                        "hash": manage_install.digest(b"edited content\n"),
                        "transaction_id": "8" * 32,
                        "retained_root": str(forging_root),
                        "role": "original_reference",
                        "slot": manage_install.LAUNCHER.as_posix(),
                        "original_hash": old_files[manage_install.LAUNCHER.as_posix()],
                    }
                ],
                "冲突待提示记录",
            )
            replay_guard = self._replay_conflict_output(self.prefix)
            self.assertIn("内容较登记时已变化", replay_guard)
            self.assertNotIn("未被修改", replay_guard)
            self.assertTrue(
                (self.base / manage_install.PRESERVED_DIR / manage_install.CONFLICT_DELIVERY_PENDING_RECORD).is_file()
            )

        with self.subTest(case="receipt semantic equality from single read"):
            self.prefix = manage_install.prefix_path(self.root / "single-read-receipt")
            self.install_previous_release()
            old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
            pending = self.base / manage_install.TRANSACTION
            eq_receipt = pending / ".preserved-concurrent-edit/receipt.json"
            eq_receipt.parent.mkdir(parents=True)
            eq_receipt.write_text(json.dumps({"schema": 1, "files": old_files}, indent=2), encoding="utf-8")
            mod_receipt = pending / f".preserved-concurrent-edit/receipt.json-{'a' * 32}"
            altered = dict(old_files)
            altered[manage_install.LAUNCHER.as_posix()] = "0" * 64
            mod_receipt.write_text(json.dumps({"schema": 1, "files": altered}), encoding="utf-8")
            staged = manage_install._stage_conflict_delivery(
                self.prefix,
                pending,
                [eq_receipt, mod_receipt],
                transaction_id="9" * 32,
                old_files=old_files,
            )
            roles = {Path(str(e["path"])).name: e["role"] for e in staged}
            self.assertEqual(roles["receipt.json"], "original_reference")
            self.assertEqual(roles[mod_receipt.name], "preserved_edit")

    def test_collision_suffixed_archive_does_not_report_phantom_live_target(self):
        with self.subTest(case="direct collection maps only real managed targets"):
            self.prefix = manage_install.prefix_path(self.root / "collision-direct")
            self.install_previous_release()
            old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
            pending = self.base / manage_install.TRANSACTION
            pending.mkdir(parents=True)
            src_a = pending / "src-a"
            src_b = pending / "src-b"
            src_c = pending / "src-c"
            src_d = pending / "src-d"
            for p, content in (
                (src_a, self.launcher.read_bytes() + b"\n# edit 1\n"),
                (src_b, self.launcher.read_bytes()),
                (src_c, b"print('main-1')\n"),
                (src_d, b"print('main-2')\n"),
            ):
                p.write_bytes(content)
            arch_l1 = manage_install._archive_concurrent_capture(pending, src_a, manage_install.LAUNCHER, prefix=self.prefix)
            arch_l2 = manage_install._archive_concurrent_capture(pending, src_b, manage_install.LAUNCHER, prefix=self.prefix)
            arch_m1 = manage_install._archive_concurrent_capture(pending, src_c, Path("app/main.py"), prefix=self.prefix)
            arch_m2 = manage_install._archive_concurrent_capture(pending, src_d, Path("app/main.py"), prefix=self.prefix)
            stray = pending / f".preserved-concurrent-edit/notes/custom-{'f' * 32}"
            stray.parent.mkdir(parents=True)
            stray.write_bytes(b"user note\n")
            self.assertIsNotNone(manage_install._ARCHIVE_COLLISION_SUFFIX.search(arch_l2.name))
            self.assertIsNotNone(manage_install._ARCHIVE_COLLISION_SUFFIX.search(arch_m2.name))

            concurrent: set[Path] = set()
            manage_install._collect_preserved_concurrent_targets(
                self.prefix, pending, concurrent, [], old_files=old_files
            )
            self.assertEqual(
                concurrent,
                {self.launcher, self.base / "app/main.py"},
            )
            self.assertNotIn(self.prefix / "bin" / arch_l2.name, concurrent)
            self.assertNotIn(self.base / "app" / arch_m2.name, concurrent)
            self.assertEqual(arch_l1.parent, arch_l2.parent)
            self.assertEqual(arch_m1.parent, arch_m2.parent)

        for live_edited in (False, True):
            for action in ("install", "update"):
                with self.subTest(live_edited=live_edited, action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"collision-e2e-{live_edited}-{action}"
                    )
                    self.install_previous_release()
                    old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
                    orig_launcher = self.launcher.read_bytes()
                    new_files = dict(old_files)
                    new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(b"new launcher\n")
                    pending = self.base / manage_install.TRANSACTION
                    pending.mkdir(parents=True)
                    (pending / manage_install.JOURNAL).write_text(
                        json.dumps({"schema": 1, "old": old_files, "new": new_files, "backup_id": "a" * 32}),
                        encoding="utf-8",
                    )
                    (pending / "new/app").mkdir(parents=True)
                    cap_1 = pending / "cap-1"
                    cap_2 = pending / "cap-2"
                    cap_1.write_bytes(orig_launcher + b"\n# archived collision edit\n")
                    cap_2.write_bytes(orig_launcher)
                    first_arch = manage_install._archive_concurrent_capture(pending, cap_1, manage_install.LAUNCHER, prefix=self.prefix)
                    second_arch = manage_install._archive_concurrent_capture(pending, cap_2, manage_install.LAUNCHER, prefix=self.prefix)
                    self.assertNotEqual(first_arch.name, second_arch.name)
                    if live_edited:
                        self.launcher.write_bytes(orig_launcher + b"\n# edited live\n")

                    with redirect_stderr(io.StringIO()), self.assertRaises(
                        manage_install._ConcurrentModificationError
                    ) as caught:
                        manage_install._raise_recovered_concurrent_abort(
                            self.prefix,
                            pending,
                            journal=manage_install._Journal(old_files=old_files, new_files=new_files, backup_id="a" * 32),
                            old_files=old_files,
                            new_files=new_files,
                            concurrent_modified={self.launcher, self.prefix / "bin" / second_arch.name},
                        )
                    message = str(caught.exception)
                    if live_edited:
                        live_part = message.split("现行受管文件编辑：", 1)[1].split("；", 1)[0]
                    else:
                        self.assertIn("涉及受管文件（现行内容与原清单一致）：", message)
                        self.assertNotIn("现行受管文件编辑：", message)
                        self.assertNotIn("保留修改", message)
                        live_part = message.split(
                            "涉及受管文件（现行内容与原清单一致）：", 1
                        )[1].split("；", 1)[0]
                    for live_target in live_part.split("、"):
                        self.assertIn(
                            Path(live_target).relative_to(self.prefix).as_posix(),
                            set(old_files) | {manage_install.RECEIPT.as_posix()},
                        )
                    self.assertNotIn(str(self.prefix / "bin" / second_arch.name), message)
                    self.assertIn(second_arch.name, message)

    def test_unknown_and_special_suffix_archive_names_do_not_crash_or_label_as_edits(self):
        special_names = (
            "-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            ".-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "..-cccccccccccccccccccccccccccccccc",
            ".DS_Store",
            "custom-dddddddddddddddddddddddddddddddd",
        )
        for idx, extra_name in enumerate(special_names):
            for action in ("install", "update", "uninstall"):
                with self.subTest(extra_name=extra_name, action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"unknown-special-{idx}-{action}"
                    )
                    self.install_previous_release()
                    orig_launcher = self.launcher.read_bytes()
                    crashed = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
pending = prefix / manage_install.BASE / manage_install.TRANSACTION
orig_rename = manage_install.rename_exclusive

def stop_on_pending(source, target):
    orig_rename(source, target)
    if Path(target) == pending:
        os._exit(73)

manage_install.rename_exclusive = stop_on_pending
raise SystemExit(manage_install.main())
""",
                            "update",
                            "--prefix",
                            str(self.prefix),
                        ],
                        cwd=ROOT,
                        env=self.env,
                        text=True,
                        capture_output=True,
                        timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    pending = self.base / manage_install.TRANSACTION
                    conflict_root = pending / ".preserved-concurrent-edit"
                    real_edit = conflict_root / manage_install.LAUNCHER
                    real_edit.parent.mkdir(parents=True, exist_ok=True)
                    real_edit_bytes = orig_launcher + b"\n# genuine archived launcher edit\n"
                    real_edit.write_bytes(real_edit_bytes)
                    extra_rel = (
                        Path(extra_name)
                        if extra_name == ".DS_Store"
                        else Path("notes") / extra_name
                    )
                    extra_file = conflict_root / extra_rel
                    extra_file.parent.mkdir(parents=True, exist_ok=True)
                    extra_bytes = f"unrelated-{extra_name}\n".encode("utf-8")
                    extra_file.write_bytes(extra_bytes)

                    res = self.manage(action, success=False)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertNotIn("ValueError", res.stderr)
                    self.assertFalse(pending.exists())
                    (retained,) = list(
                        self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
                    )
                    preserved_edit = retained / ".preserved-concurrent-edit" / manage_install.LAUNCHER
                    preserved_extra = retained / ".preserved-concurrent-edit" / extra_rel
                    self.assertEqual(preserved_edit.read_bytes(), real_edit_bytes)
                    self.assertEqual(preserved_extra.read_bytes(), extra_bytes)
                    self.assertIn(f"本轮冲突的归档编辑已保留至：{preserved_edit}", res.stderr)
                    self.assertIn(
                        f"恢复目录中的附带未知文件（与受管清单无关）已原样保留至：{preserved_extra}",
                        res.stderr,
                    )
                    self.assertIn(
                        f"附带未知文件（与受管清单无关，已原样保留）：{preserved_extra}",
                        res.stderr,
                    )
                    edit_replay_lines = [
                        line
                        for line in res.stderr.splitlines()
                        if line.startswith("本轮冲突的归档编辑已保留至：")
                    ]
                    for line in edit_replay_lines:
                        self.assertNotIn(str(preserved_extra), line)
                    archived_summary_start = res.stderr.find("；归档编辑已保留至：")
                    self.assertNotEqual(archived_summary_start, -1, res.stderr)
                    archived_summary_part = res.stderr[archived_summary_start + 1 :].split("；", 1)[0]
                    self.assertIn(str(preserved_edit), archived_summary_part)
                    self.assertNotIn(str(preserved_extra), archived_summary_part)
                    self.assertNotIn("保留修改", res.stderr)

        with self.subTest(case="late_live wording clarifies time of registration"):
            self.prefix = manage_install.prefix_path(self.root / "late-live-wording")
            self.install_previous_release()
            old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
            live_hash = manage_install.digest(self.launcher.read_bytes())
            pending = self.base / manage_install.TRANSACTION
            (pending / manage_install.BASE).mkdir(parents=True, exist_ok=True)
            manage_install._write_conflict_delivery_entries(
                self.prefix,
                manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                [
                    {
                        "path": str(self.launcher),
                        "relative": None,
                        "hash": live_hash,
                        "transaction_id": "e" * 32,
                        "retained_root": None,
                        "role": "current_reference",
                        "slot": manage_install.LAUNCHER.as_posix(),
                        "original_hash": old_files[manage_install.LAUNCHER.as_posix()],
                    }
                ],
                "冲突待提示记录",
            )
            shutil.rmtree(pending)
            self.launcher.write_bytes(self.launcher.read_bytes() + b"\n# modified after stage\n")
            rendered = self._replay_conflict_output(self.prefix)
            self.assertIn(
                f"本轮现行受管文件（登记时与原清单一致）内容较登记时已变化，已保留索引待人工核对：{self.launcher}",
                rendered,
            )

    def test_restored_compact_and_indented_receipt_clears_pending_while_modified_stays(self):
        for receipt_variant in ("compact_json", "indented_json", "modified_field"):
            for action in ("install", "update", "uninstall"):
                with self.subTest(receipt_variant=receipt_variant, action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"receipt-restore-{receipt_variant}-{action}"
                    )
                    self.install_previous_release()
                    live_receipt = self.prefix / manage_install.RECEIPT
                    old_files = manage_install.read_receipt(live_receipt)
                    compact_bytes = json.dumps(
                        {"schema": 1, "files": old_files},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode("utf-8")
                    edited_files = dict(old_files)
                    edited_files[manage_install.LAUNCHER.as_posix()] = "0" * 64
                    edited_bytes = json.dumps(
                        {"schema": 1, "files": edited_files},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode("utf-8")
                    canonical_hash = manage_install.digest(
                        manage_install.receipt_bytes(old_files)
                    )
                    manage_install._write_conflict_delivery_entries(
                        self.prefix,
                        manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                        manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                        [
                            {
                                "path": str(live_receipt),
                                "relative": None,
                                "hash": manage_install.digest(edited_bytes),
                                "transaction_id": "f" * 32,
                                "retained_root": None,
                                "role": "current_edit",
                                "slot": manage_install.RECEIPT.as_posix(),
                                "original_hash": canonical_hash,
                            }
                        ],
                        "冲突待提示记录",
                    )
                    if receipt_variant == "compact_json":
                        live_receipt.write_bytes(compact_bytes)
                    elif receipt_variant == "indented_json":
                        live_receipt.write_bytes(manage_install.receipt_bytes(old_files))
                    else:
                        live_receipt.write_bytes(
                            json.dumps(
                                {
                                    "schema": 1,
                                    "files": {**old_files, manage_install.LAUNCHER.as_posix(): "f" * 64},
                                }
                            ).encode("utf-8")
                        )

                    record = (
                        self.base
                        / manage_install.PRESERVED_DIR
                        / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    )
                    expect_success = receipt_variant != "modified_field" and action != "install"
                    res = self.manage(action, success=expect_success)
                    if receipt_variant == "modified_field":
                        self.assertIn("内容较登记时已变化", res.stderr)
                        self.assertNotIn("已恢复为原清单内容", res.stderr)
                        self.assertTrue(record.is_file())
                    else:
                        self.assertIn(
                            f"本轮冲突涉及的现行受管文件已恢复为原清单内容：{live_receipt}",
                            res.stderr,
                        )
                        self.assertNotIn("内容较登记时已变化", res.stderr)
                        self.assertFalse(record.exists())
                        followup = self.manage(
                            "install" if action == "uninstall" else "update",
                            success=True,
                        )
                        self.assertNotIn("内容较登记时已变化", followup.stderr)
                        self.assertNotIn(str(live_receipt), followup.stderr)

    def test_current_reference_receipt_canonical_equivalence_across_entrypoints(self):
        variants = (
            "original_compact_bytes",
            "reformatted_json",
            "unchanged_bytes",
            "true_change",
            "truncated_json",
        )
        for variant in variants:
            for action in ("install", "update", "uninstall"):
                with self.subTest(variant=variant, action=action):
                    self.prefix = manage_install.prefix_path(
                        self.root / f"ref-receipt-{variant}-{action}"
                    )
                    self.install_previous_release()
                    live_receipt = self.prefix / manage_install.RECEIPT
                    old_files = manage_install.read_receipt(live_receipt)
                    canonical_bytes = manage_install.receipt_bytes(old_files)
                    canonical_hash = manage_install.digest(canonical_bytes)
                    compact_bytes = json.dumps(
                        {"schema": 1, "files": old_files},
                        separators=(",", ":"),
                        ensure_ascii=False,
                    ).encode("utf-8")
                    compact_hash = manage_install.digest(compact_bytes)
                    reformatted_bytes = (
                        json.dumps(
                            {"files": dict(reversed(list(old_files.items()))), "schema": 1},
                            indent=4,
                            ensure_ascii=True,
                        )
                        .replace("\n", "\r\n")
                        .encode("utf-8")
                        + b"\r\n"
                    )
                    staged_hash = (
                        canonical_hash if variant == "original_compact_bytes" else compact_hash
                    )
                    manage_install._write_conflict_delivery_entries(
                        self.prefix,
                        manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                        manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                        [
                            {
                                "path": str(live_receipt),
                                "relative": None,
                                "hash": staged_hash,
                                "transaction_id": "e" * 32,
                                "retained_root": None,
                                "role": "current_reference",
                                "slot": manage_install.RECEIPT.as_posix(),
                                "original_hash": canonical_hash,
                            }
                        ],
                        "冲突待提示记录",
                    )
                    if variant in {"original_compact_bytes", "unchanged_bytes"}:
                        live_receipt.write_bytes(compact_bytes)
                    elif variant == "reformatted_json":
                        live_receipt.write_bytes(reformatted_bytes)
                    elif variant == "true_change":
                        live_receipt.write_bytes(
                            json.dumps(
                                {
                                    "schema": 1,
                                    "files": {
                                        **old_files,
                                        manage_install.LAUNCHER.as_posix(): "f" * 64,
                                    },
                                }
                            ).encode("utf-8")
                        )
                    else:
                        live_receipt.write_bytes(compact_bytes[:-10])

                    delivery_dir = self.base / manage_install.PRESERVED_DIR
                    record = delivery_dir / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    reported_record = delivery_dir / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD
                    expect_success = (
                        variant in {"original_compact_bytes", "reformatted_json", "unchanged_bytes"}
                        and action != "install"
                    )
                    res = self.manage(action, success=expect_success)
                    if variant in {"true_change", "truncated_json"}:
                        self.assertIn("内容较登记时已变化", res.stderr)
                        self.assertNotIn("内容与原清单一致", res.stderr)
                        self.assertTrue(record.is_file())
                        live_receipt.write_bytes(compact_bytes)
                        restored = self.manage("install", success=False)
                        self.assertIn(
                            f"本轮冲突涉及的现行受管文件（内容与原清单一致）：{live_receipt}",
                            restored.stderr,
                        )
                        self.assertNotIn("内容较登记时已变化", restored.stderr)
                        self.assertFalse(record.exists())
                        self.assertFalse(reported_record.exists())
                    else:
                        self.assertIn(
                            f"本轮冲突涉及的现行受管文件（内容与原清单一致）：{live_receipt}",
                            res.stderr,
                        )
                        self.assertNotIn("内容较登记时已变化", res.stderr)
                        self.assertFalse(record.exists())
                        self.assertFalse(reported_record.exists())
                        followup_action = "install" if action == "uninstall" else "update"
                        followup = self.manage(followup_action, success=True)
                        self.assertNotIn("内容较登记时已变化", followup.stderr)
                        self.assertNotIn("路径已移动", followup.stderr)
                        self.assertNotIn(str(live_receipt), followup.stderr)
                        if action == "uninstall":
                            self.assertEqual(followup.stderr, "")

        with self.subTest(case="archived_original_reference_receipt_keeps_raw_byte_check"):
            self.prefix = manage_install.prefix_path(
                self.root / "archived-original-ref-receipt"
            )
            self.install_previous_release()
            old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
            canonical_bytes = manage_install.receipt_bytes(old_files)
            canonical_hash = manage_install.digest(canonical_bytes)
            compact_bytes = json.dumps(
                {"schema": 1, "files": old_files},
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            retained_root = self.base.parent / f"{manage_install.PRESERVED_PREFIX}{'7' * 32}"
            archived_receipt = retained_root / ".preserved-concurrent-edit/receipt.json"
            archived_receipt.parent.mkdir(parents=True)
            archived_receipt.write_bytes(compact_bytes)
            manage_install._ensure_conflict_transaction_id(
                retained_root,
                write_marker=True,
                preferred="g" * 32,
            )
            manage_install._write_conflict_delivery_entries(
                self.prefix,
                manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                [
                    {
                        "path": str(
                            self.base
                            / manage_install.TRANSACTION
                            / ".preserved-concurrent-edit/receipt.json"
                        ),
                        "relative": ".preserved-concurrent-edit/receipt.json",
                        "hash": canonical_hash,
                        "transaction_id": "g" * 32,
                        "retained_root": str(retained_root),
                        "role": "original_reference",
                        "slot": manage_install.RECEIPT.as_posix(),
                        "original_hash": canonical_hash,
                    }
                ],
                "冲突待提示记录",
            )
            record = (
                self.base
                / manage_install.PRESERVED_DIR
                / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
            )
            rendered = self._replay_conflict_output(self.prefix)
            self.assertIn("内容较登记时已变化", rendered)
            self.assertIn(str(archived_receipt), rendered)
            self.assertTrue(record.is_file())
            self.assertEqual(archived_receipt.read_bytes(), compact_bytes)

    def test_corrupt_conflict_delivery_role_reports_install_error_without_traceback(self):
        valid_entry = {
            "path": "/tmp/placeholder",
            "relative": None,
            "hash": "a" * 64,
            "transaction_id": "b" * 32,
            "retained_root": None,
            "role": "preserved_edit",
            "slot": "bin/今日运势",
            "original_hash": "c" * 64,
        }
        bad_roles: tuple[object, ...] = ([], {})
        for record_kind in ("pending", "reported"):
            for bad_role in bad_roles:
                for action in ("install", "update", "uninstall"):
                    with self.subTest(platform="macos", record_kind=record_kind, bad_role=type(bad_role).__name__, action=action):
                        self.prefix = manage_install.prefix_path(
                            self.root / f"bad-role-{record_kind}-{type(bad_role).__name__}-{action}"
                        )
                        self.install_previous_release()
                        live_before = self.launcher.read_bytes()
                        delivery_dir = self.base / manage_install.PRESERVED_DIR
                        delivery_dir.mkdir(parents=True)
                        bad_entry = dict(valid_entry, path=str(self.launcher), role=bad_role)
                        if record_kind == "pending":
                            target_file = delivery_dir / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                        else:
                            (delivery_dir / manage_install.CONFLICT_DELIVERY_PENDING_RECORD).write_text(
                                json.dumps({"schema": 2, "entries": [dict(valid_entry, path=str(self.launcher))]}),
                                encoding="utf-8",
                            )
                            target_file = delivery_dir / manage_install.CONFLICT_DELIVERY_REPORTED_RECORD
                        payload_text = json.dumps({"schema": 2, "entries": [bad_entry]}, ensure_ascii=False)
                        target_file.write_text(payload_text, encoding="utf-8")

                        res = self.manage(action, success=False)
                        self.assertNotIn("Traceback", res.stderr)
                        self.assertNotIn("TypeError", res.stderr)
                        self.assertIn(str(target_file), res.stderr)
                        self.assertIn("条目字段损坏", res.stderr)
                        self.assertEqual(target_file.read_text(encoding="utf-8"), payload_text)
                        self.assertEqual(self.launcher.read_bytes(), live_before)

        win_launcher = Path("bin/daily-fortune.cmd")
        win_patches: dict[str, Any] = dict(
            WINDOWS=True,
            COMMAND="daily-fortune",
            BASE=Path(),
            APP=Path("app"),
            STATE=Path("state"),
            RECEIPT=Path("receipt.json"),
            LAUNCHER=win_launcher,
            INSTALL_SCRIPT=".\\install.ps1",
            installation_lock=lambda _prefix: nullcontext(),
        )
        with patch.multiple(manage_install, **win_patches), patch.object(
            manage_install.shutil, "which", return_value=None
        ):
            for bad_role in bad_roles:
                for action in ("install", "update", "uninstall"):
                    with self.subTest(platform="win_sim", bad_role=type(bad_role).__name__, action=action):
                        win_prefix = manage_install.prefix_path(
                            self.root / f"win-bad-role-{type(bad_role).__name__}-{action}"
                        )
                        (win_prefix / "bin").mkdir(parents=True)
                        (win_prefix / manage_install.LOCK_NAME).write_bytes(b"")
                        live_cmd = win_prefix / win_launcher
                        live_cmd.write_bytes(b"@echo off\r\n")
                        delivery_dir = win_prefix / manage_install.PRESERVED_DIR
                        delivery_dir.mkdir()
                        target_file = delivery_dir / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                        payload_text = json.dumps(
                            {
                                "schema": 2,
                                "entries": [
                                    dict(
                                        valid_entry,
                                        path=str(live_cmd),
                                        role=bad_role,
                                        slot=win_launcher.as_posix(),
                                    )
                                ],
                            },
                            ensure_ascii=False,
                        )
                        target_file.write_text(payload_text, encoding="utf-8")
                        self.assertFalse(manage_install._has_recoverable_windows_state(win_prefix))

                        stdout, stderr = io.StringIO(), io.StringIO()
                        with patch.object(
                            sys, "argv", ["manage_install.py", action, "--prefix", str(win_prefix)]
                        ), patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
                            self.assertEqual(manage_install.main(), 1)
                        rendered = stderr.getvalue()
                        self.assertNotIn("Traceback", rendered)
                        self.assertNotIn("TypeError", rendered)
                        if action == "install":
                            self.assertIn("拒绝覆盖", rendered)
                        else:
                            self.assertIn(str(target_file), rendered)
                            self.assertIn("条目字段损坏", rendered)
                        self.assertEqual(target_file.read_text(encoding="utf-8"), payload_text)
                        self.assertEqual(live_cmd.read_bytes(), b"@echo off\r\n")

    def _prepare_two_edit_conflict(self, name):
        self.prefix = manage_install.prefix_path(self.root / name)
        self.install_previous_release()
        old_files = manage_install.read_receipt(self.prefix / manage_install.RECEIPT)
        original = self.launcher.read_bytes()
        new_files = dict(old_files)
        new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(b"new launcher\n")
        pending = self.base / manage_install.TRANSACTION
        conflict_root = pending / ".preserved-concurrent-edit"
        archived = conflict_root / manage_install.LAUNCHER
        archived.parent.mkdir(parents=True)
        archived_bytes = original + b"\n# archived edit\n"
        archived.write_bytes(archived_bytes)
        suffixed = archived.with_name(f"{archived.name}-{'e' * 32}")
        suffixed.write_bytes(original)
        external = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / manage_install.BIN_PRESERVED_DIR
            / f"{manage_install.PRESERVED_PREFIX}{'9' * 32}"
            / manage_install.LAUNCHER.name
        )
        external.parent.mkdir(parents=True)
        external.write_bytes(original)
        live_bytes = original + b"\n# live edit\n"
        self.launcher.write_bytes(live_bytes)
        journal = manage_install._Journal(
            old_files=old_files,
            new_files=new_files,
            backup_id="d" * 32,
        )
        kwargs: dict[str, Any] = dict(
            journal=journal,
            old_files=old_files,
            new_files=new_files,
            concurrent_modified={self.launcher},
            external_preserved=(external,),
            preserved_sources=(),
        )
        return pending, kwargs, {
            "original": original,
            "archived": archived_bytes,
            "live": live_bytes,
        }

    def _assert_two_edit_report(self, stderr, expected):
        lines = stderr.splitlines()
        self.assertNotIn("另一份编辑", stderr)
        live = [line for line in lines if "本轮冲突的现行受管文件编辑位于：" in line]
        self.assertEqual(len(live), 1, stderr)
        self.assertEqual(Path(live[0].split("：", 1)[1]), self.launcher)
        self.assertEqual(self.launcher.read_bytes(), expected["live"])
        archived = [line for line in lines if "本轮冲突的归档编辑已保留至：" in line]
        self.assertEqual(len(archived), 1, stderr)
        self.assertEqual(Path(archived[0].split("：", 1)[1]).read_bytes(), expected["archived"])
        references = [line for line in lines if "原始清单参考副本（未被修改）已保留至：" in line]
        self.assertEqual(len(references), 2, stderr)
        for line in references:
            self.assertEqual(Path(line.split("：", 1)[1]).read_bytes(), expected["original"])
            self.assertNotIn("编辑已保留", line.replace("原始清单参考副本", ""))

    def test_conflict_delivery_distinguishes_two_real_edits_from_original_reference(self):
        with self.subTest(case="uninterrupted abort message"):
            pending, kwargs, expected = self._prepare_two_edit_conflict("two-edits-direct")
            output = io.StringIO()
            with redirect_stderr(output), self.assertRaises(
                manage_install._ConcurrentModificationError
            ) as caught:
                manage_install._raise_recovered_concurrent_abort(self.prefix, pending, **kwargs)
            message = str(caught.exception)
            self.assertIn(str(self.launcher), message)
            self.assertIn("归档编辑已保留至：", message)
            self.assertIn("原始清单参考副本（未被修改）：", message)
            self.assertNotIn("另一份编辑", message)
            archived_part = message.split("归档编辑已保留至：", 1)[1].split("；", 1)[0]
            self.assertEqual(Path(archived_part.split("、")[0]).read_bytes(), expected["archived"])
            self.assertEqual(len(archived_part.split("、")), 1)
            reference_part = message.split("原始清单参考副本（未被修改）：", 1)[1].split("）", 1)[0]
            for path in reference_part.split("、"):
                self.assertEqual(Path(path).read_bytes(), expected["original"])
            self.assertEqual(len(reference_part.split("、")), 2)
            self._assert_two_edit_report(output.getvalue(), expected)

        real_rename = manage_install.rename_exclusive
        real_retire = manage_install.retire_change
        for interruption in ("after_retire_rename", "after_retire_return"):
            for action in ("install", "update", "uninstall"):
                with self.subTest(interruption=interruption, action=action):
                    pending, kwargs, expected = self._prepare_two_edit_conflict(
                        f"two-edits-{interruption}-{action}"
                    )

                    def rename_then_interrupt(source, target, pending=pending):
                        real_rename(source, target)
                        if Path(source) == pending:
                            raise KeyboardInterrupt

                    def retire_then_interrupt(*args, **retire_kwargs):
                        real_retire(*args, **retire_kwargs)
                        raise KeyboardInterrupt

                    if interruption == "after_retire_rename":
                        hook = patch.object(manage_install, "rename_exclusive", rename_then_interrupt)
                    else:
                        hook = patch.object(manage_install, "retire_change", retire_then_interrupt)
                    with hook, redirect_stderr(io.StringIO()), self.assertRaises(KeyboardInterrupt):
                        manage_install._raise_recovered_concurrent_abort(
                            self.prefix, pending, **kwargs
                        )
                    self.assertFalse(pending.exists())
                    record = (
                        self.base
                        / manage_install.PRESERVED_DIR
                        / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    )
                    self.assertTrue(record.is_file())
                    retry = self.manage(action, success=False)
                    self._assert_two_edit_report(retry.stderr, expected)
                    self.assertFalse(record.exists())

    def test_clean_maintenance_does_not_create_conflict_delivery_directory(self):
        self.prefix = self.root / "clean-no-delivery-directory"
        delivery = self.base / manage_install.PRESERVED_DIR
        for action in ("install", "update", "uninstall"):
            self.manage(action)
            self.assertFalse(delivery.exists(), action)

    def test_windows_install_preflight_replays_pending_conflict_delivery_and_rejects_invalid(self):
        win_launcher = Path("bin/daily-fortune.cmd")
        patches: dict[str, Any] = dict(
            WINDOWS=True,
            COMMAND="daily-fortune",
            BASE=Path(),
            APP=Path("app"),
            STATE=Path("state"),
            RECEIPT=Path("receipt.json"),
            LAUNCHER=win_launcher,
            INSTALL_SCRIPT=".\\install.ps1",
            installation_lock=lambda _prefix: nullcontext(),
        )
        original = b"@echo off\r\nrem original reference\r\n"
        old_hash = manage_install.digest(original)

        def build(name, *, stage=True):
            prefix = manage_install.prefix_path(self.root / name)
            (prefix / "bin").mkdir(parents=True)
            (prefix / manage_install.LOCK_NAME).write_bytes(b"")
            live = prefix / win_launcher
            live.write_bytes(original + b"rem live edit\r\n")
            if not stage:
                return prefix
            pending = prefix / manage_install.TRANSACTION
            internal = pending / ".preserved-concurrent-edit" / win_launcher
            internal.parent.mkdir(parents=True)
            internal.write_bytes(original + b"rem archived edit\r\n")
            reference = (
                prefix
                / "bin"
                / manage_install.BIN_PRESERVED_DIR
                / f"{manage_install.PRESERVED_PREFIX}{'a' * 32}"
                / win_launcher.name
            )
            reference.parent.mkdir(parents=True)
            reference.write_bytes(original)
            slot = win_launcher.as_posix()
            manage_install._stage_conflict_delivery(
                prefix,
                pending,
                [live, internal, reference],
                transaction_id="c" * 32,
                metadata={
                    live: ("current_edit", slot, old_hash),
                    internal: ("preserved_edit", slot, old_hash),
                    reference: ("original_reference", slot, old_hash),
                },
            )
            retained = prefix / manage_install.PRESERVED_DIR / (
                f"{manage_install.PRESERVED_PREFIX}{'b' * 32}"
            )
            manage_install._bind_conflict_delivery_destination(prefix, retained, "c" * 32)
            pending.rename(retained)
            return prefix

        with patch.multiple(manage_install, **patches), patch.object(
            manage_install.shutil, "which", return_value=None
        ):
            for action in ("install", "update", "uninstall"):
                with self.subTest(action=action):
                    prefix = build(f"win-conflict-{action}")
                    record = prefix / manage_install.PRESERVED_DIR / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                    self.assertTrue(manage_install._has_valid_pending_conflict_delivery(prefix))
                    calls: list[Path] = []

                    def refuse(target_prefix, calls=calls):
                        calls.append(target_prefix)
                        raise manage_install.InstallError("拒绝覆盖（测试占位）")

                    stdout, stderr = io.StringIO(), io.StringIO()
                    with patch.object(manage_install, action, side_effect=refuse), patch.object(
                        sys, "argv", ["manage_install.py", action, "--prefix", str(prefix)]
                    ), patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
                        self.assertEqual(manage_install.main(), 1)
                    rendered = stderr.getvalue()
                    self.assertEqual(calls, [prefix])
                    self.assertIn("本轮冲突的现行受管文件编辑位于：", rendered)
                    self.assertIn("本轮冲突的归档编辑已保留至：", rendered)
                    self.assertIn("原始清单参考副本（未被修改）已保留至：", rendered)
                    self.assertNotIn("另一份编辑", rendered)
                    self.assertLess(
                        rendered.index("现行受管文件编辑"),
                        rendered.index("拒绝覆盖（测试占位）"),
                    )
                    self.assertFalse(record.exists())
                    self.assertEqual((prefix / win_launcher).read_bytes(), original + b"rem live edit\r\n")

            with self.subTest(case="invalid records are not recoverable state"):
                valid = build("win-conflict-invalid-missing-lock")
                (valid / manage_install.LOCK_NAME).unlink()
                self.assertFalse(manage_install._has_recoverable_windows_state(valid))

                if sys.platform != "win32":
                    symlinked = build("win-conflict-invalid-symlink")
                    moved = self.root / "win-conflict-outside-delivery"
                    (symlinked / manage_install.PRESERVED_DIR).rename(moved)
                    (symlinked / manage_install.PRESERVED_DIR).symlink_to(
                        moved, target_is_directory=True
                    )
                    self.assertFalse(manage_install._has_recoverable_windows_state(symlinked))

                none = build("win-conflict-invalid-none", stage=False)
                self.assertFalse(manage_install._has_recoverable_windows_state(none))

                empty = build("win-conflict-invalid-empty", stage=False)
                manage_install._write_conflict_delivery_entries(
                    empty,
                    manage_install.CONFLICT_DELIVERY_PENDING_RECORD,
                    manage_install.CONFLICT_DELIVERY_PENDING_TEMP_RECORD,
                    [],
                    "冲突待提示记录",
                )
                self.assertFalse(manage_install._has_recoverable_windows_state(empty))

                corrupt = build("win-conflict-invalid-corrupt", stage=False)
                delivery = corrupt / manage_install.PRESERVED_DIR
                delivery.mkdir()
                record = delivery / manage_install.CONFLICT_DELIVERY_PENDING_RECORD
                record.write_text("{", encoding="utf-8")
                self.assertFalse(manage_install._has_recoverable_windows_state(corrupt))
                stdout, stderr = io.StringIO(), io.StringIO()
                with patch.object(
                    sys, "argv", ["manage_install.py", "install", "--prefix", str(corrupt)]
                ), patch.object(sys, "stdout", stdout), patch.object(sys, "stderr", stderr):
                    self.assertEqual(manage_install.main(), 1)
                self.assertIn("拒绝覆盖", stderr.getvalue())
                self.assertEqual(record.read_text(encoding="utf-8"), "{")

    def test_historical_archive_missing_before_and_after_first_print_reports_factual_status(self):
        for interruption in ("before_first_print", "after_print_before_reported"):
            for move_kind in ("file", "parent_directory"):
                with self.subTest(interruption=interruption, move=move_kind):
                    prefix = self.root / f"historical-factual-{interruption}-{move_kind}"
                    bin_preserved = (
                        prefix / manage_install.LAUNCHER.parent / manage_install.BIN_PRESERVED_DIR
                    )
                    missing_dir = bin_preserved / f"{manage_install.PRESERVED_PREFIX}{'1' * 32}"
                    kept_dir = bin_preserved / f"{manage_install.PRESERVED_PREFIX}{'2' * 32}"
                    missing = missing_dir / manage_install.LAUNCHER.name
                    kept = kept_dir / manage_install.LAUNCHER.name
                    for target, data in ((missing, b"first archive\n"), (kept, b"second archive\n")):
                        target.parent.mkdir(parents=True)
                        target.write_bytes(data)
                    pending = prefix / manage_install.BASE / manage_install.TRANSACTION
                    conflict_root = pending / ".preserved-concurrent-edit"
                    conflict_root.mkdir(parents=True)
                    for historical in (missing, kept):
                        manage_install._record_historical_external_pending(conflict_root, historical)
                        manage_install._record_historical_external_preserved(conflict_root, historical)
                    if interruption == "after_print_before_reported":
                        first = io.StringIO()
                        with patch.object(
                            manage_install,
                            "_record_historical_external_reported",
                            side_effect=KeyboardInterrupt,
                        ), redirect_stderr(first), self.assertRaises(KeyboardInterrupt):
                            manage_install._collect_preserved_concurrent_targets(
                                prefix, pending, set(), []
                            )
                        self.assertIn(f"发现归属不明的早期冲突归档（可能来自旧事务，不作为本轮编辑，请人工核对）：{missing}", first.getvalue())
                        self.assertNotIn("先前已提示", first.getvalue())
                        self.assertNotIn("视为用户已处理", first.getvalue())
                        reported = conflict_root / manage_install.HISTORICAL_EXTERNAL_REPORTED_RECORD
                        self.assertNotIn(str(missing), reported.read_text(encoding="utf-8") if reported.exists() else "")
                    if move_kind == "file":
                        missing.rename(missing.with_name("saved-by-user"))
                    else:
                        missing_dir.rename(missing_dir.with_name("saved-dir-by-user"))

                    retry = io.StringIO()
                    concurrent: set[Path] = set()
                    with redirect_stderr(retry):
                        manage_install._collect_preserved_concurrent_targets(
                            prefix, pending, concurrent, []
                        )
                    retry_rendered = retry.getvalue()
                    self.assertIn(f"历史冲突归档已不在原位置，已记录该状态：{missing}", retry_rendered)
                    self.assertNotIn("先前已提示", retry_rendered)
                    self.assertNotIn("视为用户已处理", retry_rendered)
                    self.assertIn(str(kept), retry_rendered)
                    self.assertEqual(concurrent, {prefix / manage_install.LAUNCHER})
                    self.assertEqual(kept.read_bytes(), b"second archive\n")
                    self.assertEqual(
                        json.loads((conflict_root / manage_install.HISTORICAL_EXTERNAL_PENDING_RECORD).read_text(encoding="utf-8")),
                        [],
                    )
                    self.assertEqual(
                        set(json.loads((conflict_root / manage_install.HISTORICAL_EXTERNAL_REPORTED_RECORD).read_text(encoding="utf-8"))),
                        {str(missing), str(kept)},
                    )

        for action in ("install", "update", "uninstall"):
            with self.subTest(entrypoint=action):
                self.prefix = manage_install.prefix_path(
                    self.root / f"historical-factual-entry-{action}"
                )
                self.install_previous_release()
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
pending = prefix / manage_install.BASE / manage_install.TRANSACTION
orig_rename = manage_install.rename_exclusive

def stop_on_pending(source, target):
    orig_rename(source, target)
    if Path(target) == pending:
        os._exit(73)

manage_install.rename_exclusive = stop_on_pending
raise SystemExit(manage_install.main())
""",
                        "update",
                        "--prefix",
                        str(self.prefix),
                    ],
                    cwd=ROOT,
                    env=self.env,
                    text=True,
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                pending = self.base / manage_install.TRANSACTION
                conflict_root = pending / ".preserved-concurrent-edit"
                conflict_root.mkdir(parents=True, exist_ok=True)
                bin_preserved = (
                    self.prefix / manage_install.LAUNCHER.parent / manage_install.BIN_PRESERVED_DIR
                )
                missing = (
                    bin_preserved
                    / f"{manage_install.PRESERVED_PREFIX}{'3' * 32}"
                    / manage_install.LAUNCHER.name
                )
                kept = (
                    bin_preserved
                    / f"{manage_install.PRESERVED_PREFIX}{'4' * 32}"
                    / manage_install.LAUNCHER.name
                )
                for target, data in ((missing, b"missing archive\n"), (kept, b"kept archive\n")):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    manage_install._record_historical_external_pending(conflict_root, target)
                    manage_install._record_historical_external_preserved(conflict_root, target)
                missing.rename(missing.with_name("moved-by-user"))
                live_edit = self.launcher.read_bytes() + b"\n# live edit during historical notice\n"
                self.launcher.write_bytes(live_edit)

                result = self.manage(action, success=False)
                self.assertIn(
                    f"历史冲突归档已不在原位置，已记录该状态：{missing}",
                    result.stderr,
                )
                self.assertNotIn("先前已提示", result.stderr)
                self.assertNotIn("视为用户已处理", result.stderr)
                self.assertIn(str(kept), result.stderr)
                self.assertEqual(kept.read_bytes(), b"kept archive\n")
                self.assertEqual(self.launcher.read_bytes(), live_edit)
                self.assertFalse(pending.exists())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_unlink_preserved_notice_is_reprinted_and_guard_is_reaped(self):
        launcher = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / f"{manage_install.STAGED_LAUNCHER_PREFIX}{'4' * 32}"
        )
        launcher.parent.mkdir(parents=True)
        raw = b"#!/bin/sh\necho path notice original\n"
        edited = b"#!/bin/sh\necho path notice EDITED!!\n"
        self.assertEqual(len(raw), len(edited))
        launcher.write_bytes(raw)
        info = launcher.lstat()
        item = manage_install._VerifiedFile(
            rel=launcher.relative_to(self.prefix).as_posix(),
            rel_path=launcher.relative_to(self.prefix),
            dev=info.st_dev,
            ino=info.st_ino,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            expected_kind="file",
            expected_hash=manage_install.digest(raw),
        )
        held = os.open(launcher, os.O_RDWR)
        real_preserve = manage_install._preserve_launcher_last_name

        def interrupt_after_notice(prefix, guard):
            os.lseek(held, 0, os.SEEK_SET)
            os.write(held, edited)
            os.fsync(held)
            target = real_preserve(prefix, guard)
            raise KeyboardInterrupt(target)

        interrupted_output = io.StringIO()
        try:
            with (
                patch.object(
                    manage_install,
                    "_preserve_launcher_last_name",
                    side_effect=interrupt_after_notice,
                ),
                redirect_stderr(interrupted_output),
                self.assertRaises(KeyboardInterrupt),
            ):
                manage_install._unlink_verified_file(
                    self.prefix,
                    item,
                    prefix=self.prefix,
                )
        finally:
            os.close(held)

        preserved = [
            path
            for path in self.prefix.rglob("*")
            if (
                path.is_file()
                and path.parent.name.startswith(
                    manage_install.UNLINK_PRESERVED_PREFIX
                )
                and path.read_bytes() == edited
            )
        ]
        self.assertEqual(len(preserved), 1)
        target = preserved[0]
        notice = target.parent / manage_install.UNLINK_PRESERVED_NOTICE
        self.assertTrue(notice.is_file())
        self.assertIn(str(target), interrupted_output.getvalue())
        guards = list(
            self.prefix.rglob(
                ".daily-fortune-unlink-guard-*"
            )
        )
        self.assertTrue(guards)

        retry_output = io.StringIO()
        with redirect_stderr(retry_output):
            manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertIn(str(target), retry_output.getvalue())
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), edited)
        self.assertFalse(notice.exists())
        self.assertFalse(
            list(self.prefix.rglob(".daily-fortune-unlink-guard-*"))
        )

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_unlink_preserved_notice_is_rebuilt_from_hardlink_pair(self):
        guard = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / (
                ".daily-fortune-unlink-guard-"
                f"{'5' * 32}-"
                f"{manage_install.LAUNCHER.name}"
            )
        )
        guard.parent.mkdir(parents=True)
        raw = b"hardlink-pair archive without notice\n"
        guard.write_bytes(raw)
        initial_output = io.StringIO()
        with redirect_stderr(initial_output):
            target = manage_install._preserve_launcher_last_name(
                self.prefix,
                guard,
            )
        notice = target.parent / manage_install.UNLINK_PRESERVED_NOTICE
        notice.unlink()

        retry_output = io.StringIO()
        with redirect_stderr(retry_output):
            manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertIn(str(target), retry_output.getvalue())
        self.assertEqual(target.read_bytes(), raw)
        self.assertFalse(guard.exists())
        self.assertFalse(notice.exists())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_unlink_preserved_notice_with_one_link_skips_guard_walk(self):
        guard = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / (
                ".daily-fortune-unlink-guard-"
                f"{'6' * 32}-"
                f"{manage_install.LAUNCHER.name}"
            )
        )
        guard.parent.mkdir(parents=True)
        guard.write_bytes(b"single-link pending notice\n")
        with redirect_stderr(io.StringIO()):
            target = manage_install._preserve_launcher_last_name(
                self.prefix,
                guard,
            )
        guard.unlink()
        notice = target.parent / manage_install.UNLINK_PRESERVED_NOTICE
        self.assertTrue(notice.is_file())

        retry_output = io.StringIO()
        with (
            patch.object(
                manage_install,
                "_unlink_guard_paths",
                side_effect=AssertionError("single-link archive must not scan guards"),
            ),
            redirect_stderr(retry_output),
        ):
            manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertIn(str(target), retry_output.getvalue())
        self.assertTrue(target.is_file())
        self.assertFalse(notice.exists())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_unlink_preserved_notice_reaps_guard_moved_to_quarantine(self):
        guard = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / (
                ".daily-fortune-unlink-guard-"
                f"{'7' * 32}-"
                f"{manage_install.LAUNCHER.name}"
            )
        )
        guard.parent.mkdir(parents=True)
        raw = b"guard moved into nested quarantine\n"
        guard.write_bytes(raw)
        with redirect_stderr(io.StringIO()):
            target = manage_install._preserve_launcher_last_name(
                self.prefix,
                guard,
            )
        outer = guard.parent / f".{guard.name}.unlink-outer0001"
        outer.mkdir()
        hidden = outer / guard.name
        guard.rename(hidden)
        inner = outer / f".{guard.name}.unlink-inner001"
        inner.mkdir()
        deepest = inner / guard.name
        hidden.rename(deepest)
        user_note = outer / "keep-user-note"
        user_note.write_bytes(b"do not remove")

        retry_output = io.StringIO()
        with redirect_stderr(retry_output):
            manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertIn(str(target), retry_output.getvalue())
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), raw)
        self.assertFalse(deepest.exists())
        self.assertFalse(inner.exists())
        self.assertTrue(outer.exists())
        self.assertEqual(user_note.read_bytes(), b"do not remove")
        self.assertFalse(
            (target.parent / manage_install.UNLINK_PRESERVED_NOTICE).exists()
        )

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_unlink_preserved_notice_removes_orphan_empty_quarantine(self):
        guard = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / (
                ".daily-fortune-unlink-guard-"
                f"{'3' * 32}-"
                f"{manage_install.LAUNCHER.name}"
            )
        )
        guard.parent.mkdir(parents=True)
        guard.write_bytes(b"removed guard before directory cleanup\n")
        with redirect_stderr(io.StringIO()):
            target = manage_install._preserve_launcher_last_name(
                self.prefix,
                guard,
            )
        empty_quarantine = (
            guard.parent
            / f".{guard.name}.unlink-empty003"
        )
        empty_quarantine.mkdir()
        guard.unlink()
        notice = target.parent / manage_install.UNLINK_PRESERVED_NOTICE
        self.assertTrue(notice.is_file())
        self.assertTrue(empty_quarantine.is_dir())

        output = io.StringIO()
        with redirect_stderr(output):
            manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertIn(str(target), output.getvalue())
        self.assertFalse(empty_quarantine.exists())
        self.assertFalse(notice.exists())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_recover_cleans_empty_quarantine_without_notice(self):
        guard = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / (
                ".daily-fortune-unlink-guard-"
                f"{'a' * 32}-"
                f"{manage_install.LAUNCHER.name}"
            )
        )
        guard.parent.mkdir(parents=True)
        guard.write_bytes(b"notice already gone\n")
        with redirect_stderr(io.StringIO()):
            target = manage_install._preserve_launcher_last_name(
                self.prefix,
                guard,
            )
        notice = target.parent / manage_install.UNLINK_PRESERVED_NOTICE
        notice.unlink()
        quarantine = guard.parent / f".{guard.name}.unlink-nonotice"
        quarantine.mkdir()
        hidden = quarantine / guard.name
        guard.rename(hidden)
        hidden.unlink()
        self.assertTrue(quarantine.is_dir())
        self.assertFalse(notice.exists())

        manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertTrue(target.is_file())
        self.assertFalse(quarantine.exists())
        self.assertFalse(notice.exists())

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_unlink_preserved_notice_reaps_guard_in_retired_transaction(self):
        retired = (
            (self.prefix / manage_install.BASE).parent
            / f"{manage_install.PRESERVED_PREFIX}{'d' * 32}"
        )
        guard = (
            retired
            / manage_install.LAUNCHER.parent
            / (
                ".daily-fortune-unlink-guard-"
                f"{'e' * 32}-"
                f"{manage_install.LAUNCHER.name}"
            )
        )
        guard.parent.mkdir(parents=True)
        raw = b"retired hidden guard edit\n"
        guard.write_bytes(raw)
        archive_root = (
            self.prefix
            / manage_install.BIN_PRESERVED_DIR
        )
        archive_dir = (
            archive_root
            / f"{manage_install.UNLINK_PRESERVED_PREFIX}{'f' * 32}"
        )
        archive_dir.mkdir(parents=True)
        target = archive_dir / manage_install.LAUNCHER.name
        os.link(guard, target)
        manage_install._write_unlink_preserved_notice(self.prefix, target)
        quarantine = guard.parent / f".{guard.name}.unlink-retired1"
        quarantine.mkdir()
        hidden = quarantine / guard.name
        guard.rename(hidden)

        output = io.StringIO()
        with redirect_stderr(output):
            manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertIn(str(target), output.getvalue())
        self.assertEqual(target.read_bytes(), raw)
        self.assertFalse(hidden.exists())
        self.assertFalse(quarantine.exists())
        self.assertFalse(
            (target.parent / manage_install.UNLINK_PRESERVED_NOTICE).exists()
        )

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_unlink_preserved_notice_keeps_replaced_guard_path(self):
        guard = (
            self.prefix
            / manage_install.LAUNCHER.parent
            / (
                ".daily-fortune-unlink-guard-"
                f"{'c' * 32}-"
                f"{manage_install.LAUNCHER.name}"
            )
        )
        guard.parent.mkdir(parents=True)
        guard.write_bytes(b"archived launcher before replacement\n")
        with redirect_stderr(io.StringIO()):
            target = manage_install._preserve_launcher_last_name(
                self.prefix,
                guard,
            )
        original_matches = manage_install._matching_unlink_guards
        replaced = False

        def replace_after_match(prefix, preserved):
            nonlocal replaced
            matches = original_matches(prefix, preserved)
            if matches and not replaced:
                replaced = True
                guard.unlink()
                guard.write_bytes(b"unrelated replacement file\n")
            return matches

        output = io.StringIO()
        with (
            patch.object(
                manage_install,
                "_matching_unlink_guards",
                side_effect=replace_after_match,
            ),
            redirect_stderr(output),
        ):
            manage_install._recover_unlink_preserved_notices(self.prefix)

        self.assertTrue(replaced)
        self.assertEqual(guard.read_bytes(), b"unrelated replacement file\n")
        self.assertTrue(target.is_file())
        self.assertTrue(
            (target.parent / manage_install.UNLINK_PRESERVED_NOTICE).is_file()
        )
        self.assertIn("路径已被替换", output.getvalue())

    @unittest.skipUnless(sys.platform == "darwin", "需要 macOS 扩展 ACL")
    def test_cross_volume_copies_and_stream_restore_preserve_darwin_acl(self):
        source = self.root / "acl-source"
        copied = self.root / "acl-copy"
        restored = self.root / "acl-restored"
        raw = b"#!/bin/sh\necho acl\n"
        source.write_bytes(raw)
        source.chmod(0o775)
        acl_set = subprocess.run(
            ["/bin/chmod", "+a", "everyone allow readattr", str(source)],
            capture_output=True,
            text=True,
        )
        if acl_set.returncode:
            self.skipTest("当前临时目录不支持扩展 ACL。")

        def acl_bytes(path: Path) -> bytes:
            with path.open("rb") as stream:
                return manage_install._darwin_acl_bytes_fd(stream.fileno(), path)

        original_acl = acl_bytes(source)
        self.assertTrue(original_acl)
        manage_install._write_copy_with_metadata(source, copied, raw)
        self.assertEqual(copied.read_bytes(), raw)
        self.assertEqual(copied.stat().st_mode & 0o777, 0o775)
        self.assertEqual(acl_bytes(copied), original_acl)

        info = source.lstat()
        with source.open("rb") as stream:
            source.unlink()
            published = manage_install._restore_unlinked_stream(stream, restored, info)
        self.assertEqual(published, restored)
        self.assertEqual(restored.read_bytes(), raw)
        self.assertEqual(restored.stat().st_mode & 0o777, 0o775)
        self.assertEqual(acl_bytes(restored), original_acl)

    def test_copy_skips_os_stamped_provenance_but_keeps_user_xattrs(self):
        # macOS accepts writes to com.apple.provenance and silently keeps its own value,
        # so files installed by one app used to be impossible to copy from another.
        provenance = b"com.apple.provenance"
        stored = {
            "source": {provenance: b"installed-by-another-app", b"user.note": b"keep me"},
            "target": {provenance: b"stamped-by-this-app"},
        }

        def listxattr(arg, buffer, size, options):
            names = b"".join(name + b"\0" for name in stored[arg])
            if buffer is not None:
                buffer.raw = names
            return len(names)

        def getxattr(arg, name, buffer, size, position, options):
            value = stored[arg][name]
            if buffer is not None:
                buffer.raw = value
            return len(value)

        def setxattr(arg, name, buffer, size, position, options):
            if name != provenance:
                stored[arg][name] = buffer.raw[:size]
            return 0

        manage_install._copy_darwin_xattrs(
            listxattr, getxattr, setxattr, "source", "target", Path("source"), Path("target"), 0,
        )
        self.assertEqual(
            stored["target"],
            {provenance: b"stamped-by-this-app", b"user.note": b"keep me"},
        )

    def test_windows_launcher_runs_bound_python_once(self):
        python = self.root / "Python 3.11 & 100%.exe"
        # The PowerShell scripts vetted sys.executable, so an ambient PYTHON is ignored.
        with patch.object(manage_install, "WINDOWS", True), \
                patch.object(sys, "executable", str(python)), \
                patch.dict(os.environ, {"PYTHON": "/unrelated/python"}):
            launcher = manage_install.launcher_bytes(self.prefix).decode("utf-8")
        self.assertNotIn("/unrelated/python", launcher)
        escaped = str(python).replace("%", "%%")
        self.assertIn(f'if exist "{escaped}" goto run-python', launcher)
        self.assertIn(f'"{escaped}" -I -B', launcher)
        self.assertEqual(launcher.count(" -I -B "), 1)
        self.assertNotIn("sys.version_info", launcher)
        self.assertLess(
            launcher.index("setlocal DisableDelayedExpansion"),
            launcher.index("chcp 65001"),
        )
        self.assertIn('for /f "tokens=2 delims=:" %%A in (\'chcp 2^>nul\')', launcher)
        self.assertIn("chcp %DAILY_FORTUNE_CODEPAGE%", launcher)
        self.assertIn("endlocal & exit /b %DAILY_FORTUNE_EXIT%", launcher)

    def test_empty_prefix_argument_never_uses_current_directory(self):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(MANAGER), "install", "--prefix", ""],
            cwd=self.root, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("不能为空", result.stderr)
        self.assertFalse((self.root / "bin").exists())
        self.assertFalse((self.root / "share").exists())

    def test_write_new_closes_handle_if_fstat_fails(self):
        target = self.root / "partial"
        handles = []
        original_open = os.open

        def track_open(*args, **kwargs):
            fd = original_open(*args, **kwargs)
            handles.append(fd)
            return fd

        with patch.object(manage_install.os, "open", side_effect=track_open), \
                patch.object(manage_install.os, "fstat", side_effect=OSError("fstat failed")):
            with self.assertRaisesRegex(OSError, "fstat failed"):
                manage_install.write_new(target, b"data", 0o600)
        self.assertEqual(len(handles), 1)
        with self.assertRaises(OSError):
            os.fstat(handles[0])
        target.unlink()

    def test_failed_windows_install_cleanup_helpers(self):
        prefix = self.root / "failed-windows"
        prefix.mkdir()
        lock = prefix / manage_install.LOCK_NAME
        lock.write_bytes(b"")
        manage_install._cleanup_failed_windows_install(prefix, True, False)
        self.assertFalse(prefix.exists())

    def test_missing_python_has_clear_shell_diagnostic(self):
        env = dict(self.env, PYTHON=str(self.root / "missing-python"))
        for script in ("install.sh", "uninstall.sh", "update.sh"):
            with self.subTest(script=script):
                result = subprocess.run(["/bin/sh", str(ROOT / script)], capture_output=True, text=True, env=env)
                self.assertEqual(result.returncode, 1)
                self.assertIn("找不到 Python 3", result.stderr)
        self.assertFalse(self.prefix.exists())

    def test_cleanup_preserves_unverified_cleanup_and_staging_directories(self):
        self.base.mkdir(parents=True)
        payloads = manage_install.application_payloads()
        new_files = {relative: manage_install.digest(content) for relative, content in payloads.items()}
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(
                manage_install.launcher_bytes(self.prefix)
            )
        journal_bytes = json.dumps({"schema": 1, "old": None, "new": new_files}).encode("utf-8")

        cleanup_notes = self.base / f"{manage_install.CLEANUP_PREFIX}notes"
        cleanup_notes.mkdir()
        (cleanup_notes / "note.txt").write_text("keep cleanup notes", encoding="utf-8")

        cleanup_uuid = self.base / f"{manage_install.CLEANUP_PREFIX}0123456789abcdef0123456789abcdef"
        cleanup_uuid.mkdir()
        (cleanup_uuid / manage_install.JOURNAL).write_bytes(journal_bytes)
        (cleanup_uuid / "note.txt").write_text("keep uuid note", encoding="utf-8")

        staging = self.base / manage_install.STAGING
        (staging / "new/app/daily_fortune").mkdir(parents=True)
        (staging / manage_install.JOURNAL).write_bytes(journal_bytes)
        (staging / "new/app/daily_fortune/local_notes.py").write_text("# keep local py\n", encoding="utf-8")

        installed = self.manage("install")
        self.assertIn("安装完成", installed.stdout)
        self.assertIn("已保留至", installed.stderr)
        self.assertFalse(cleanup_notes.exists())
        self.assertFalse(cleanup_uuid.exists())
        self.assertFalse(staging.exists())

        preserved = sorted(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        self.assertEqual(len(preserved), 3)
        individual = [
            {
                path.relative_to(directory).as_posix(): path.read_text(encoding="utf-8")
                for path in directory.rglob("*")
                if path.is_file() and path.name != manage_install.JOURNAL
            }
            for directory in preserved
        ]
        self.assertIn({"note.txt": "keep cleanup notes"}, individual)
        self.assertIn({"note.txt": "keep uuid note"}, individual)
        self.assertIn({"new/app/daily_fortune/local_notes.py": "# keep local py\n"}, individual)
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_recovery_handles_unreadable_new_dir_after_live_app_published(self):
        driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
saved_app = prefix / manage_install.BASE / manage_install.TRANSACTION / "app/daily_fortune"
rename = manage_install.rename_exclusive

def interrupt(source, target):
    rename(source, target)
    if Path(target) == saved_app:
        os._exit(73)

manage_install.rename_exclusive = interrupt
raise SystemExit(manage_install.main())
"""
        for action in ("uninstall", "update"):
            with self.subTest(action=action):
                self.prefix = self.root / f"unreadable-new-{action}"
                self.install_previous_release()
                self.run_installed("--plain")
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                pending = self.base / manage_install.TRANSACTION
                staged = pending / "new"
                self.assertTrue((self.base / "app").is_dir())
                self.assertTrue((self.base / "receipt.json").is_file())
                staged.chmod(0o000)
                try:
                    if os.access(staged, os.R_OK):
                        staged.chmod(0o700)
                        self.skipTest("当前账号绕过目录读权限，不能可靠模拟不可读写目录。")
                    result = self.manage(action)
                finally:
                    for directory in (staged, *self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*/new")):
                        if directory.exists():
                            directory.chmod(0o700)
                self.assertIn("已恢复上次未完成", result.stdout)
                self.assertIn("已保留至", result.stderr)
                self.assertFalse(pending.exists())
                (preserved,) = self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
                self.assertTrue((preserved / "new").is_dir())
                self.assertEqual(len(list(preserved.glob(".preserved-unreadable-new-*/app/releases/*/main.py"))), 1)
                if action == "uninstall":
                    self.assertIn("卸载完成", result.stdout)
                    self.assertFalse((self.base / "app").exists())
                    self.assertFalse((self.base / "receipt.json").exists())
                    self.assertTrue((self.base / "state/user-id").is_file())
                else:
                    self.assertIn("更新完成", result.stdout)
                    self.assertIn("今日运势", self.run_installed("--version"))
                    self.assertIn("同日诸元未变", self.run_installed())
                    self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_read_only_share_parent_preserves_unknown_transaction_entries_in_base(self):
        self.prefix = self.root / "readonly-share-preserved"
        (self.prefix / "bin").mkdir(parents=True)
        self.base.mkdir(parents=True)
        self.interrupt_after_move("install", 2)
        pending = self.base / manage_install.TRANSACTION
        (pending / "debug-note.txt").write_text("preserve in base", encoding="utf-8")
        share_dir = self.base.parent
        share_dir.chmod(0o555)
        try:
            if os.access(share_dir, os.W_OK):
                self.skipTest("当前账号绕过目录写权限，不能可靠模拟只读父目录。")
            installed = self.manage("install")
            self.assertIn("安装完成", installed.stdout)
            self.assertIn("debug-note.txt", installed.stderr)
            self.assertFalse(pending.exists())
            (preserved,) = (self.base / manage_install.PRESERVED_DIR).glob(
                f"{manage_install.PRESERVED_PREFIX}*"
            )
            self.assertEqual((preserved / "debug-note.txt").read_text(encoding="utf-8"), "preserve in base")
            self.assertIn("今日运势", self.run_installed("--version"))
            uninstalled = self.manage("uninstall")
            self.assertIn("卸载完成", uninstalled.stdout)
            self.assertEqual((preserved / "debug-note.txt").read_text(encoding="utf-8"), "preserve in base")
        finally:
            share_dir.chmod(0o755)

    def test_windows_reinstall_recovers_verified_cleanup_dir_before_install_check(self):
        win_base = Path()
        win_launcher = Path("bin/daily-fortune.cmd")
        win_app = Path("app")
        win_state = Path("state")
        win_receipt = Path("receipt.json")

        unverified = self.root / "win-unverified-cleanup"
        (unverified / "bin").mkdir(parents=True)
        (unverified / manage_install.LOCK_NAME).write_bytes(b"")
        unverified_cleanup = unverified / f"{manage_install.CLEANUP_PREFIX}notes"
        unverified_cleanup.mkdir()
        (unverified_cleanup / "note.txt").write_text("keep note", encoding="utf-8")

        empty_non_uuid = self.root / "win-empty-non-uuid"
        (empty_non_uuid / "bin").mkdir(parents=True)
        (empty_non_uuid / manage_install.LOCK_NAME).write_bytes(b"")
        (empty_non_uuid / f"{manage_install.CLEANUP_PREFIX}notes").mkdir()

        empty_uuid = self.root / "win-empty-uuid"
        (empty_uuid / "bin").mkdir(parents=True)
        (empty_uuid / manage_install.LOCK_NAME).write_bytes(b"")
        (empty_uuid / f"{manage_install.CLEANUP_PREFIX}fedcba9876543210fedcba9876543210").mkdir()

        init_install = self.root / "win-init-install"
        (init_install / "bin").mkdir(parents=True)
        (init_install / manage_install.LOCK_NAME).write_bytes(b"")
        (init_install / f"{manage_install.INIT_PREFIX}install-0123456789abcdef0123456789abcdef").mkdir()

        verified = self.root / "win-verified-cleanup"
        (verified / "bin").mkdir(parents=True)
        (verified / manage_install.LOCK_NAME).write_bytes(b"")
        verified_cleanup = verified / f"{manage_install.CLEANUP_PREFIX}0123456789abcdef0123456789abcdef"
        verified_cleanup.mkdir()
        sample_app = b"print('ok')\n"
        sample_init = b'__version__ = "1.6.1"\n'
        sample_cmd = b"@echo off\r\n"
        old_files = {
            "app/main.py": manage_install.digest(sample_app),
            "app/daily_fortune/__init__.py": manage_install.digest(sample_init),
            win_launcher.as_posix(): manage_install.digest(sample_cmd),
        }
        (verified_cleanup / manage_install.JOURNAL).write_text(
            json.dumps({"schema": 1, "old": old_files, "new": None}),
            encoding="utf-8",
        )
        (verified_cleanup / "receipt.json").write_bytes(manage_install.receipt_bytes(old_files))

        with patch.multiple(
            manage_install,
            WINDOWS=True,
            COMMAND="daily-fortune",
            BASE=win_base,
            APP=win_app,
            STATE=win_state,
            RECEIPT=win_receipt,
            LAUNCHER=win_launcher,
            installation_lock=lambda _prefix: nullcontext(),
        ):
            self.assertFalse(manage_install._has_recoverable_windows_state(unverified))
            self.assertFalse(manage_install._has_recoverable_windows_state(empty_non_uuid))
            self.assertTrue(manage_install._has_recoverable_windows_state(empty_uuid))
            self.assertTrue(manage_install._has_recoverable_windows_state(init_install))
            self.assertTrue(manage_install._has_recoverable_windows_state(verified))

            installed_calls: list[Path] = []

            def fake_install(target_prefix):
                installed_calls.append(target_prefix)

            with patch.object(manage_install.shutil, "which", return_value=None), \
                    patch.object(manage_install, "install", side_effect=fake_install):
                stdout, stderr = io.StringIO(), io.StringIO()
                with patch.object(sys, "argv", ["manage_install.py", "install", "--prefix", str(unverified)]), \
                        patch.object(sys, "stdout", stdout), \
                        patch.object(sys, "stderr", stderr):
                    self.assertEqual(manage_install.main(), 1)
                self.assertIn("拒绝覆盖", stderr.getvalue())
                self.assertEqual(installed_calls, [])
                self.assertEqual((unverified_cleanup / "note.txt").read_text(encoding="utf-8"), "keep note")

                stdout, stderr = io.StringIO(), io.StringIO()
                with patch.object(sys, "argv", ["manage_install.py", "install", "--prefix", str(verified)]), \
                        patch.object(sys, "stdout", stdout), \
                        patch.object(sys, "stderr", stderr):
                    self.assertEqual(manage_install.main(), 0, stderr.getvalue())
                self.assertEqual(installed_calls, [verified.resolve()])
                self.assertFalse(verified_cleanup.exists())

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_early_staging_interruptions_are_recovered_by_all_actions(self):
        payloads = manage_install.application_payloads()

        def setup_state(case: str) -> Optional[Path]:
            self.base.mkdir(parents=True, exist_ok=True)
            (self.prefix / "bin").mkdir(parents=True, exist_ok=True)
            with patch.dict(os.environ, {"PYTHON": sys.executable}):
                launcher_bytes = manage_install.launcher_bytes(self.prefix)
            new_files = {relative: manage_install.digest(content) for relative, content in payloads.items()}
            new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(launcher_bytes)
            staged_launcher_rel = (
                manage_install.LAUNCHER.parent / f"{manage_install.STAGED_LAUNCHER_PREFIX}0123456789abcdef0123456789abcdef"
            ).as_posix()
            journal_bytes = json.dumps(
                {
                    "schema": 1,
                    "old": None,
                    "new": new_files,
                    "staged_launcher": staged_launcher_rel,
                }
            ).encode("utf-8")

            if case == "empty_init":
                (self.base / f"{manage_install.INIT_PREFIX}install-0123456789abcdef0123456789abcdef").mkdir()
                return None
            if case == "zero_journal_init":
                init_dir = self.base / f"{manage_install.INIT_PREFIX}install-0123456789abcdef0123456789abcdef"
                init_dir.mkdir()
                (init_dir / manage_install.JOURNAL).write_bytes(b"")
                return init_dir
            staging = self.base / manage_install.STAGING
            (staging / "new/app/daily_fortune").mkdir(parents=True)
            (staging / manage_install.JOURNAL).write_bytes(journal_bytes)
            if case == "zero_main_staging":
                (staging / "new/app/main.py").write_bytes(b"")
                return staging
            if case == "partial_main_staging":
                (staging / "new/app/main.py").write_bytes(b"32-byte partial content!........")
                return staging
            for relative, content in payloads.items():
                dest = staging / "new" / Path(relative).relative_to(manage_install.BASE)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            (staging / "new" / manage_install.RECEIPT.name).write_bytes(manage_install.receipt_bytes(new_files))
            (self.prefix / staged_launcher_rel).write_bytes(launcher_bytes)
            (staging / "note.txt").write_text("keep early note", encoding="utf-8")
            return staging

        for case in ("empty_init", "zero_journal_init", "zero_main_staging", "partial_main_staging", "complete_plus_note"):
            for action, expected_marker in (("install", "安装完成"), ("update", "安装完成"), ("uninstall", "卸载完成")):
                with self.subTest(case=case, action=action):
                    self.prefix = self.root / f"early-{case}-{action}"
                    created = setup_state(case)
                    result = self.manage(action)
                    self.assertIn("已撤销上次未完成的首次安装", result.stdout)
                    self.assertIn(expected_marker, result.stdout)
                    if created is not None:
                        self.assertFalse(created.exists())
                    self.assertEqual(list((self.prefix / "bin").glob(f"{manage_install.STAGED_LAUNCHER_PREFIX}*")), [])
                    preserved = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                    if case == "empty_init":
                        self.assertEqual(preserved, [])
                    else:
                        self.assertEqual(len(preserved), 1)
                        if case == "zero_journal_init":
                            self.assertEqual((preserved[0] / manage_install.JOURNAL).read_bytes(), b"")
                        elif case == "zero_main_staging":
                            self.assertEqual((preserved[0] / "new/app/main.py").read_bytes(), b"")
                        elif case == "partial_main_staging":
                            self.assertEqual(
                                (preserved[0] / "new/app/main.py").read_bytes(),
                                b"32-byte partial content!........",
                            )
                        else:
                            self.assertEqual((preserved[0] / "note.txt").read_text(encoding="utf-8"), "keep early note")
                    if action == "uninstall":
                        self.assertFalse((self.base / "app").exists())
                    else:
                        self.assertIn("今日运势", self.run_installed("--version"))
                        self.manage("uninstall")

        self.prefix = self.root / "bare-empty-staging"
        self.base.mkdir(parents=True)
        (self.base / manage_install.STAGING).mkdir()
        uninstall_bare = self.manage("uninstall", success=False)
        self.assertIn("卸载失败", uninstall_bare.stderr)
        self.assertEqual(len(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))), 1)
        self.manage("install")
        self.manage("uninstall")

    def test_delete_verified_tree_preserves_concurrently_modified_or_added_files(self):
        payloads = manage_install.application_payloads()
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            new_files = {relative: manage_install.digest(content) for relative, content in payloads.items()}
            new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(
                manage_install.launcher_bytes(self.prefix)
            )
        journal_obj = manage_install._Journal(old_files=None, new_files=new_files)
        rid = manage_install._release_id_for_files(new_files)
        assert rid is not None
        rel_pkg = f"releases/{rid}/daily_fortune"

        def build_tree(name: str) -> Path:
            tree = self.root / name
            (tree / "new/app" / rel_pkg).mkdir(parents=True)
            (tree / manage_install.JOURNAL).write_text(
                json.dumps(journal_obj.to_dict(), ensure_ascii=False),
                encoding="utf-8",
            )
            (tree / "new/app/main.py").write_bytes(payloads[f"{manage_install.BASE}/app/main.py"])
            (tree / f"new/app/releases/{rid}/main.py").write_bytes(
                payloads[f"{manage_install.BASE}/app/releases/{rid}/main.py"]
            )
            (tree / f"new/app/{rel_pkg}/__init__.py").write_bytes(
                payloads[f"{manage_install.BASE}/app/{rel_pkg}/__init__.py"]
            )
            return tree

        tree_modified = build_tree("concurrent-modified")
        inspection_mod = manage_install._verified_cleanup_subset(tree_modified, journal_obj, root_label=tree_modified.name)
        self.assertEqual(inspection_mod.unknown, [])
        (tree_modified / "new/app/main.py").write_bytes(b"# concurrently modified\n")
        leftovers_mod = manage_install._delete_verified_tree(tree_modified, inspection_mod)
        self.assertIn("new/app/main.py", leftovers_mod)
        self.assertEqual((tree_modified / "new/app/main.py").read_bytes(), b"# concurrently modified\n")
        self.assertTrue((tree_modified / manage_install.JOURNAL).is_file())

        tree_added = build_tree("concurrent-added")
        inspection_add = manage_install._verified_cleanup_subset(tree_added, journal_obj, root_label=tree_added.name)
        self.assertEqual(inspection_add.unknown, [])
        (tree_added / f"new/app/{rel_pkg}/concurrent_note.py").write_text("# new note\n", encoding="utf-8")
        leftovers_add = manage_install._delete_verified_tree(tree_added, inspection_add)
        self.assertTrue(leftovers_add)
        self.assertEqual(
            (tree_added / f"new/app/{rel_pkg}/concurrent_note.py").read_text(encoding="utf-8"),
            "# new note\n",
        )
        self.assertTrue((tree_added / manage_install.JOURNAL).is_file())

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_recovery_preflights_bin_permissions_and_compensates_midflight_error(self):
        crash_driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
swap = manage_install.rename_swap

def interrupt_swap(source, target):
    swap(source, target)
    if Path(target) == live_receipt:
        os._exit(73)

manage_install.rename_swap = interrupt_swap
raise SystemExit(manage_install.main())
"""
        self.prefix = self.root / "preflight-readonly-bin"
        self.install_previous_release()
        self.run_installed("--plain")
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", crash_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        pending = self.base / manage_install.TRANSACTION
        receipt_path = self.base / "receipt.json"
        expected_receipt = receipt_path.read_bytes()
        expected_launcher = self.launcher.read_bytes()
        self.assertEqual(manage_install.check_installation(self.prefix, allow_pending=True), manage_install.read_receipt(receipt_path))

        bin_dir = self.launcher.parent
        bin_dir.chmod(0o555)
        try:
            if os.access(bin_dir, os.W_OK):
                self.skipTest("当前账号绕过目录写权限，不能可靠模拟只读 bin 目录。")
            blocked = self.manage("update", success=False)
            self.assertIn("恢复所需目录缺少写入或执行权限", blocked.stderr)
            self.assertEqual(receipt_path.read_bytes(), expected_receipt)
            self.assertEqual(self.launcher.read_bytes(), expected_launcher)
            self.assertTrue(pending.is_dir())
            self.assertIn("今日运势", self.run_installed("--version"))
        finally:
            bin_dir.chmod(0o755)

        recovered = self.manage("update")
        self.assertIn("已恢复上次未完成", recovered.stdout)
        self.assertIn("更新完成", recovered.stdout)
        self.assertFalse(pending.exists())
        self.manage("uninstall")

        self.prefix = self.root / "midflight-compensate"
        self.install_previous_release()
        crashed2 = subprocess.run(
            [sys.executable, "-B", "-c", crash_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed2.returncode, 73, crashed2.stdout + crashed2.stderr)
        receipt2 = (self.base / "receipt.json").read_bytes()
        real_rename = manage_install.rename_exclusive
        calls = 0

        def fail_second(source, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated midflight rename failure")
            real_rename(source, target)

        with patch.object(manage_install, "rename_exclusive", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "simulated midflight rename failure"):
                manage_install.recover_change(self.prefix)
        self.assertEqual((self.base / "receipt.json").read_bytes(), receipt2)
        self.assertTrue((self.base / "app/main.py").is_file())
        self.assertTrue(self.launcher.is_file())
        self.assertTrue((self.base / manage_install.TRANSACTION).is_dir())
        self.manage("update")
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_unwritable_retired_cleanup_subdir_is_preserved_without_blocking_reinstall(self):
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
            [sys.executable, "-B", "-c", driver, "uninstall", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        (cleanup_dir,) = self.base.glob(f"{manage_install.CLEANUP_PREFIX}*")
        locked_subdir = next(cleanup_dir.glob("app/releases/*/daily_fortune"))
        locked_subdir.chmod(0o555)
        try:
            if os.access(locked_subdir, os.W_OK):
                self.skipTest("当前账号绕过目录写权限，不能可靠模拟只读子目录。")
            installed = self.manage("install")
            self.assertIn("安装完成", installed.stdout)
            self.assertIn("已保留至", installed.stderr)
            self.assertFalse(cleanup_dir.exists())
            (preserved,) = self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
            self.assertTrue(next(preserved.glob("app/releases/*/daily_fortune/__init__.py")).is_file())
            self.assertIn("今日运势", self.run_installed("--version"))
        finally:
            if locked_subdir.exists():
                locked_subdir.chmod(0o700)
            for item in self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*/app/releases/*/daily_fortune"):
                item.chmod(0o700)
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_initial_install_succeeds_across_bin_and_share_volumes(self):
        exdev_driver = """
import errno
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
real_rename = manage_install.rename_exclusive

def side_by_volume(source, target):
    src = Path(source).resolve()
    dst = Path(target).resolve()
    crosses = (
        (src.is_relative_to(bin_dir) and dst.is_relative_to(share_dir))
        or (src.is_relative_to(share_dir) and dst.is_relative_to(bin_dir))
    )
    if crosses:
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    real_rename(source, target)

manage_install.rename_exclusive = side_by_volume
raise SystemExit(manage_install.main())
"""
        self.prefix = self.root / "cross-volume-install"
        result = subprocess.run(
            [sys.executable, "-B", "-c", exdev_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("安装完成", result.stdout)
        self.assertEqual(list((self.prefix / "bin").glob(f"{manage_install.STAGED_LAUNCHER_PREFIX}*")), [])
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")

        self.prefix = self.root / "cross-volume-crash-recover"
        crash_driver = """
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
launcher = prefix / manage_install.LAUNCHER
real_rename = manage_install.rename_exclusive

def interrupt(source, target):
    real_rename(source, target)
    if Path(target) == launcher:
        os._exit(73)

manage_install.rename_exclusive = interrupt
raise SystemExit(manage_install.main())
"""
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", crash_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        recovered = subprocess.run(
            [sys.executable, "-B", "-c", exdev_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertIn("已撤销上次未完成的首次安装", recovered.stdout)
        self.assertIn("安装完成", recovered.stdout)
        self.assertEqual(list((self.prefix / "bin").glob(f"{manage_install.STAGED_LAUNCHER_PREFIX}*")), [])
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")

    def test_empty_non_uuid_cleanup_dir_is_preserved_not_deleted(self):
        self.base.mkdir(parents=True)
        notes_empty = self.base / f"{manage_install.CLEANUP_PREFIX}notes"
        notes_empty.mkdir()
        uuid_empty = self.base / f"{manage_install.CLEANUP_PREFIX}fedcba9876543210fedcba9876543210"
        uuid_empty.mkdir()

        installed = self.manage("install")
        self.assertIn("安装完成", installed.stdout)
        self.assertIn("已保留至", installed.stderr)
        self.assertFalse(notes_empty.exists())
        self.assertFalse(uuid_empty.exists())
        preserved = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        self.assertEqual(len(preserved), 1)
        self.assertEqual(list(preserved[0].iterdir()), [])
        self.manage("uninstall")

    def test_non_uuid_prefixed_archives_with_valid_journals_are_preserved_not_deleted(self):
        self.base.mkdir(parents=True)
        (self.prefix / "bin").mkdir(parents=True)
        payloads = manage_install.application_payloads()
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            launcher_content = manage_install.launcher_bytes(self.prefix)
        new_files = {relative: manage_install.digest(content) for relative, content in payloads.items()}
        new_files[manage_install.LAUNCHER.as_posix()] = manage_install.digest(launcher_content)
        staged_launcher_rel = (
            manage_install.LAUNCHER.parent
            / f"{manage_install.STAGED_LAUNCHER_PREFIX}0123456789abcdef0123456789abcdef"
        ).as_posix()
        (self.prefix / staged_launcher_rel).write_bytes(launcher_content)
        journal_bytes = json.dumps(
            {
                "schema": 1,
                "old": None,
                "new": new_files,
                "staged_launcher": staged_launcher_rel,
            }
        ).encode("utf-8")

        cleanup_notes = self.base / f"{manage_install.CLEANUP_PREFIX}notes"
        init_notes = self.base / f"{manage_install.INIT_PREFIX}notes"
        for archive in (cleanup_notes, init_notes):
            (archive / "new/app/daily_fortune").mkdir(parents=True)
            (archive / manage_install.JOURNAL).write_bytes(journal_bytes)
            for relative, content in payloads.items():
                dest = archive / "new" / Path(relative).relative_to(manage_install.BASE)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            (archive / "new" / manage_install.RECEIPT.name).write_bytes(
                manage_install.receipt_bytes(new_files)
            )

        with patch.multiple(
            manage_install,
            WINDOWS=True,
            BASE=Path(),
            APP=Path("app"),
            RECEIPT=Path("receipt.json"),
        ):
            win_cleanup = self.root / "win-archive-cleanup"
            (win_cleanup / f"{manage_install.CLEANUP_PREFIX}notes").mkdir(parents=True)
            (win_cleanup / manage_install.LOCK_NAME).write_bytes(b"")
            (win_cleanup / f"{manage_install.CLEANUP_PREFIX}notes/journal.json").write_bytes(journal_bytes)
            self.assertFalse(manage_install._has_recoverable_windows_state(win_cleanup))

            win_init = self.root / "win-archive-init"
            (win_init / f"{manage_install.INIT_PREFIX}notes").mkdir(parents=True)
            (win_init / manage_install.LOCK_NAME).write_bytes(b"")
            (win_init / f"{manage_install.INIT_PREFIX}notes/journal.json").write_bytes(journal_bytes)
            self.assertFalse(manage_install._has_recoverable_windows_state(win_init))

        installed = self.manage("install")
        self.assertIn("安装完成", installed.stdout)
        self.assertIn("已保留至", installed.stderr)
        self.assertFalse(cleanup_notes.exists())
        self.assertFalse(init_notes.exists())
        self.assertTrue((self.prefix / staged_launcher_rel).is_file())
        preserved = sorted(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        self.assertEqual(len(preserved), 2)
        for directory in preserved:
            self.assertEqual(
                len([p for p in directory.rglob("*") if p.is_file()]),
                len(payloads) + 2,
            )
            self.assertEqual(
                (directory / "new/app/main.py").read_bytes(),
                payloads[f"{manage_install.BASE}/app/main.py"],
            )
        (self.prefix / staged_launcher_rel).unlink()
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_retrying_committed_install_or_uninstall_after_commit_rename_succeeds(self):
        commit_driver = """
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
        self.prefix = self.root / "committed-install"
        crashed_install = subprocess.run(
            [sys.executable, "-B", "-c", commit_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed_install.returncode, 73, crashed_install.stdout + crashed_install.stderr)
        self.assertTrue((self.base / "app").is_dir())
        self.assertTrue((self.base / "receipt.json").is_file())
        self.assertTrue(self.launcher.is_file())
        self.assertEqual(len(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}installed-*"))), 1)

        retried_install = self.manage("install")
        self.assertIn("安装完成", retried_install.stdout)
        self.assertEqual(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}*")), [])
        self.assertIn("今日运势", self.run_installed("--version"))
        self.assertIn("符卡：", self.run_installed("--plain"))
        self.manage("install", success=False)

        crashed_uninstall = subprocess.run(
            [sys.executable, "-B", "-c", commit_driver, "uninstall", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed_uninstall.returncode, 73, crashed_uninstall.stdout + crashed_uninstall.stderr)
        self.assertFalse((self.base / "app").exists())
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.base / "receipt.json").exists())
        self.assertTrue((self.base / "state/user-id").is_file())
        self.assertEqual(len(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}uninstalled-*"))), 1)

        retried_uninstall = self.manage("uninstall")
        self.assertIn("卸载完成", retried_uninstall.stdout)
        self.assertEqual(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}*")), [])
        self.assertTrue((self.base / "state/user-id").is_file())
        self.manage("uninstall", success=False)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_takeover_survives_transient_bin_permission_failure(self):
        crash_driver = """
import os
import sys
from scripts import manage_install

def crash(_app):
    os._exit(73)

manage_install.verify_application = crash
raise SystemExit(manage_install.main())
"""
        self.prefix = self.root / "takeover-retry"
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", crash_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        marker = self.base / manage_install.PENDING_INSTALL_MARKER

        self.launcher.parent.chmod(0o555)
        try:
            if os.access(self.launcher.parent, os.W_OK):
                self.skipTest("当前账号绕过目录写权限，不能可靠模拟只读 bin 目录。")
            failed = self.manage("update", success=False)
            self.assertTrue(marker.is_file(), failed.stdout + failed.stderr)
        finally:
            self.launcher.parent.chmod(0o755)

        self.launcher.write_text("sentinel", encoding="utf-8")
        conflict = self.manage("update", success=False)
        self.assertIn("拒绝覆盖", conflict.stderr)
        self.assertTrue(marker.is_file())
        self.launcher.unlink()

        retried = self.manage("update")
        self.assertIn("已撤销上次未完成的首次安装", retried.stdout)
        self.assertIn("安装完成", retried.stdout)
        self.assertFalse(marker.exists())
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")

        self.prefix = self.root / "takeover-cancel"
        crashed2 = subprocess.run(
            [sys.executable, "-B", "-c", crash_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed2.returncode, 73, crashed2.stdout + crashed2.stderr)
        self.launcher.parent.chmod(0o555)
        try:
            if os.access(self.launcher.parent, os.W_OK):
                self.skipTest("当前账号绕过目录写权限，不能可靠模拟只读 bin 目录。")
            self.manage("update", success=False)
        finally:
            self.launcher.parent.chmod(0o755)
        marker2 = self.base / manage_install.PENDING_INSTALL_MARKER
        self.assertTrue(marker2.is_file())
        cancelled = self.manage("uninstall")
        self.assertIn("已撤销上次未完成的首次安装", cancelled.stdout)
        self.assertIn("卸载完成", cancelled.stdout)
        self.assertFalse(marker2.exists())
        self.manage("install")
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_cross_volume_preserve_falls_back_to_base_preserved_on_exdev(self):
        exdev_driver = """
import errno
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
base_dir = (prefix / manage_install.BASE).resolve()
share_dir = base_dir.parent.resolve()
real_rename = manage_install.rename_exclusive

def fail_share_preserve(source, target):
    src = Path(source).resolve()
    dst = Path(target).resolve()
    if (
        src.is_relative_to(base_dir)
        and dst.parent == share_dir
        and dst.name.startswith(manage_install.PRESERVED_PREFIX)
    ):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    real_rename(source, target)

manage_install.rename_exclusive = fail_share_preserve
raise SystemExit(manage_install.main())
"""
        self.prefix = self.root / "cross-vol-preserve-install"
        self.base.mkdir(parents=True)
        staging = self.base / manage_install.STAGING
        staging.mkdir()
        (staging / "note.txt").write_text("keep cross volume note", encoding="utf-8")

        installed = subprocess.run(
            [sys.executable, "-B", "-c", exdev_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertIn("安装完成", installed.stdout)
        self.assertIn("已保留至", installed.stderr)
        (preserved_install,) = (self.base / manage_install.PRESERVED_DIR).glob(
            f"{manage_install.PRESERVED_PREFIX}*"
        )
        self.assertEqual((preserved_install / "note.txt").read_text(encoding="utf-8"), "keep cross volume note")
        self.manage("uninstall")
        self.assertEqual((preserved_install / "note.txt").read_text(encoding="utf-8"), "keep cross volume note")

        self.prefix = self.root / "cross-vol-preserve-update"
        self.install_previous_release()
        self.interrupt_after_move("update", 2)
        pending = self.base / manage_install.TRANSACTION
        (pending / "tx-note.txt").write_text("keep tx cross volume note", encoding="utf-8")

        updated = subprocess.run(
            [sys.executable, "-B", "-c", exdev_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertIn("已恢复上次未完成", updated.stdout)
        self.assertIn("更新完成", updated.stdout)
        self.assertIn("tx-note.txt", updated.stderr)
        (preserved_tx,) = (self.base / manage_install.PRESERVED_DIR).glob(
            f"{manage_install.PRESERVED_PREFIX}*"
        )
        self.assertEqual((preserved_tx / "tx-note.txt").read_text(encoding="utf-8"), "keep tx cross volume note")
        self.manage("uninstall")
        self.assertEqual((preserved_tx / "tx-note.txt").read_text(encoding="utf-8"), "keep tx cross volume note")

    def test_uninstall_cleans_verified_modules_at_and_above_one_mib(self):
        install_driver = """
import sys
from scripts import manage_install

size = int(sys.argv.pop(1))
orig_payloads = manage_install._source_payloads

def with_large_module():
    payloads = orig_payloads()
    content = b"# " + b"a" * (size - 2)
    assert len(content) == size
    payloads["daily_fortune/big_payload.py"] = content
    return payloads

manage_install._source_payloads = with_large_module
raise SystemExit(manage_install.main())
"""
        for size in (1024 * 1024, 1024 * 1024 + 1):
            with self.subTest(size=size):
                self.prefix = self.root / f"large-module-{size}"
                installed = subprocess.run(
                    [sys.executable, "-B", "-c", install_driver, str(size), "install", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
                module_path = next((self.base / "app/releases").glob("*/daily_fortune/big_payload.py"))
                self.assertEqual(module_path.stat().st_size, size)

                uninstalled = self.manage("uninstall")
                self.assertIn("卸载完成", uninstalled.stdout)
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")), [])
                self.assertEqual(list((self.base / manage_install.PRESERVED_DIR).glob("*")), [])
                self.assertEqual(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}*")), [])
                self.assertFalse((self.base / "app").exists())

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_committed_install_and_uninstall_with_notes_succeed_on_retry(self):
        driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

note_name = sys.argv.pop(1)
note_text = sys.argv.pop(1)
orig_retire = manage_install.retire_change
orig_move = manage_install._move_to_preserved

def retire_with_note(prefix, pending, *args, **kwargs):
    (pending / note_name).write_text(note_text, encoding="utf-8")
    return orig_retire(prefix, pending, *args, **kwargs)

def stop_after_preserve(prefix, source):
    dest = orig_move(prefix, source)
    os._exit(73)

manage_install.retire_change = retire_with_note
manage_install._move_to_preserved = stop_after_preserve
raise SystemExit(manage_install.main())
"""
        interrupted_install = subprocess.run(
            [
                sys.executable, "-B", "-c", driver,
                "install-note.txt", "keep install note",
                "install", "--prefix", str(self.prefix),
            ],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(interrupted_install.returncode, 73, interrupted_install.stdout + interrupted_install.stderr)
        self.assertTrue((self.base / manage_install.COMMITTED_MARKER).is_file())
        (preserved_install,) = list(
            self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
        )
        self.assertEqual((preserved_install / "install-note.txt").read_text(encoding="utf-8"), "keep install note")

        retry_install = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(retry_install.returncode, 0, retry_install.stdout + retry_install.stderr)
        self.assertIn("安装完成", retry_install.stdout)
        self.assertFalse((self.base / manage_install.COMMITTED_MARKER).exists())
        self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
        resolved_prefix = manage_install.prefix_path(self.prefix)
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            expected = manage_install._expected_install_files(resolved_prefix)
        self.assertEqual(manage_install.check_installation(resolved_prefix), expected)
        self.assertIn("今日运势", self.run_installed("--version"))
        self.assertEqual((preserved_install / "install-note.txt").read_text(encoding="utf-8"), "keep install note")
        self.manage("install", success=False)

        interrupted_uninstall = subprocess.run(
            [
                sys.executable, "-B", "-c", driver,
                "uninstall-note.txt", "keep uninstall note",
                "uninstall", "--prefix", str(self.prefix),
            ],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(
            interrupted_uninstall.returncode, 73, interrupted_uninstall.stdout + interrupted_uninstall.stderr
        )
        self.assertTrue((self.base / manage_install.COMMITTED_MARKER).is_file())
        self.assertFalse((self.base / "app").exists())
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.base / "receipt.json").exists())
        preserved_dirs = set(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        preserved_dirs.discard(preserved_install)
        (preserved_uninstall,) = list(preserved_dirs)
        self.assertEqual((preserved_uninstall / "uninstall-note.txt").read_text(encoding="utf-8"), "keep uninstall note")

        retry_uninstall = subprocess.run(
            ["/bin/sh", str(ROOT / "uninstall.sh"), "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(retry_uninstall.returncode, 0, retry_uninstall.stdout + retry_uninstall.stderr)
        self.assertIn("卸载完成", retry_uninstall.stdout)
        self.assertFalse((self.base / manage_install.COMMITTED_MARKER).exists())
        self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
        self.assertEqual((preserved_install / "install-note.txt").read_text(encoding="utf-8"), "keep install note")
        self.assertEqual((preserved_uninstall / "uninstall-note.txt").read_text(encoding="utf-8"), "keep uninstall note")
        self.manage("uninstall", success=False)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_committed_install_preserves_commit_record_on_transient_verify_failure(self):
        driver = """
import os
import sys
from scripts import manage_install

orig_rename = manage_install.rename_exclusive

def stop_on_cleanup_move(source, target):
    orig_rename(source, target)
    if target.name.startswith(manage_install.CLEANUP_PREFIX + "installed-"):
        os._exit(73)

manage_install.rename_exclusive = stop_on_cleanup_move
raise SystemExit(manage_install.main())
"""
        for legacy_cleanup_only in (False, True):
            with self.subTest(legacy_cleanup_only=legacy_cleanup_only):
                self.prefix = self.root / f"verify-fail-{legacy_cleanup_only}"
                interrupted = subprocess.run(
                    [sys.executable, "-B", "-c", driver, "install", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(interrupted.returncode, 73, interrupted.stdout + interrupted.stderr)
                self.assertEqual(len(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}installed-*"))), 1)
                committed_marker = self.base / manage_install.COMMITTED_MARKER
                self.assertTrue(committed_marker.is_file())
                if legacy_cleanup_only:
                    committed_marker.unlink()

                def restore_launcher_mode(path: Path = self.launcher) -> None:
                    if path.exists():
                        path.chmod(0o755)

                self.addCleanup(restore_launcher_mode)
                self.launcher.chmod(0o644)
                first_retry = self.manage("install", success=False)
                self.assertIn("程序验证失败", first_retry.stderr)
                self.assertEqual(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}installed-*")), [])
                self.assertTrue(committed_marker.is_file())

                self.launcher.chmod(0o755)
                second_retry = self.manage("install")
                self.assertIn("安装完成", second_retry.stdout)
                self.assertFalse(committed_marker.exists())
                self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
                self.assertIn("今日运势", self.run_installed("--version"))
                self.manage("install", success=False)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_pending_install_marker_atomic_publish_and_survives_commit_eio(self):
        stop_staging_driver = """
import os
import sys
from scripts import manage_install

def stop_in_staging(app):
    os._exit(73)

manage_install.verify_application = stop_in_staging
raise SystemExit(manage_install.main())
"""
        crash_marker_tmp_driver = """
import os
import sys
from scripts import manage_install

orig_write_new = manage_install.write_new

def crash_on_marker_tmp(path, content, mode, *, sync=False):
    if path.name.startswith(manage_install.MARKER_TMP_PREFIX):
        path.write_bytes(b"")
        os._exit(73)
    return orig_write_new(path, content, mode, sync=sync)

manage_install.write_new = crash_on_marker_tmp
raise SystemExit(manage_install.main())
"""
        for followup in ("install", "update", "uninstall"):
            with self.subTest(atomic_followup=followup):
                self.prefix = self.root / f"atomic-marker-{followup}"
                staged = subprocess.run(
                    [sys.executable, "-B", "-c", stop_staging_driver, "install", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(staged.returncode, 73, staged.stdout + staged.stderr)

                aborted_marker = subprocess.run(
                    [sys.executable, "-B", "-c", crash_marker_tmp_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(aborted_marker.returncode, 73, aborted_marker.stdout + aborted_marker.stderr)
                self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
                temps = list(self.base.glob(f"{manage_install.MARKER_TMP_PREFIX}*"))
                self.assertEqual(len(temps), 1)
                self.assertEqual(temps[0].stat().st_size, 0)

                resumed = self.manage(followup)
                self.assertEqual(list(self.base.glob(f"{manage_install.MARKER_TMP_PREFIX}*")), [])
                self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
                self.assertFalse((self.base / manage_install.COMMITTED_MARKER).exists())
                if followup == "uninstall":
                    self.assertIn("卸载完成", resumed.stdout)
                    self.assertFalse((self.base / "app").exists())
                    self.assertFalse(self.launcher.exists())
                    self.assertFalse((self.base / "receipt.json").exists())
                else:
                    self.assertIn("今日运势", self.run_installed("--version"))

        commit_eio_driver = """
import errno
import sys
from scripts import manage_install

orig_rename = manage_install.rename_exclusive
failed_once = False

def fail_commit_once(source, target):
    global failed_once
    if not failed_once and target.name.startswith(manage_install.CLEANUP_PREFIX):
        failed_once = True
        raise OSError(errno.EIO, "injected commit failure")
    return orig_rename(source, target)

manage_install.rename_exclusive = fail_commit_once
raise SystemExit(manage_install.main())
"""
        self.prefix = self.root / "commit-eio-retry"
        staged = subprocess.run(
            [sys.executable, "-B", "-c", stop_staging_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(staged.returncode, 73, staged.stdout + staged.stderr)

        failed_takeover = subprocess.run(
            [sys.executable, "-B", "-c", commit_eio_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(failed_takeover.returncode, 1, failed_takeover.stdout + failed_takeover.stderr)
        self.assertFalse((self.base / "app").exists())
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.base / "receipt.json").exists())
        self.assertFalse((self.base / manage_install.COMMITTED_MARKER).exists())
        self.assertTrue((self.base / manage_install.PENDING_INSTALL_MARKER).is_file())
        self.assertTrue(manage_install._has_pending_install_marker(self.prefix))

        retried_update = self.manage("update")
        self.assertIn("已撤销上次未完成的首次安装", retried_update.stdout)
        self.assertIn("安装完成", retried_update.stdout)
        self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
        self.assertFalse((self.base / manage_install.COMMITTED_MARKER).exists())
        self.assertIn("今日运势", self.run_installed("--version"))

        self.prefix = self.root / "user-marker-protection"
        self.base.mkdir(parents=True)
        user_pending = self.base / manage_install.PENDING_INSTALL_MARKER
        user_pending.write_text("do not overwrite", encoding="utf-8")
        rejected = self.manage("install", success=False)
        self.assertEqual(user_pending.read_text(encoding="utf-8"), "do not overwrite")
        self.assertTrue(rejected.stderr)
        user_pending.unlink()

        non_marker_tmp = self.base / f"{manage_install.MARKER_TMP_PREFIX}{'a' * 32}"
        non_marker_tmp.write_text('{"note": "keep"}', encoding="utf-8")
        installed_with_note = self.manage("install")
        self.assertIn("安装完成", installed_with_note.stdout)
        self.assertFalse(non_marker_tmp.exists())
        (preserved_tmp,) = list(
            self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
        )
        self.assertEqual(preserved_tmp.read_text(encoding="utf-8"), '{"note": "keep"}')

        win_prefix = self.root / "win-marker-state"
        win_base = win_prefix / manage_install.BASE
        win_base.mkdir(parents=True)
        (win_prefix / manage_install.LOCK_NAME).write_text("lock", encoding="utf-8")
        win_tmp = win_base / f"{manage_install.MARKER_TMP_PREFIX}{'b' * 32}"
        win_tmp.write_text('{"note": "keep"}', encoding="utf-8")
        self.assertFalse(manage_install._has_recoverable_windows_state(win_prefix))
        win_tmp.write_bytes(b"")
        self.assertTrue(manage_install._has_recoverable_windows_state(win_prefix))
        win_tmp.unlink()
        win_committed = win_base / manage_install.COMMITTED_MARKER
        win_committed.write_text("{corrupt", encoding="utf-8")
        self.assertFalse(manage_install._has_recoverable_windows_state(win_prefix))
        win_committed.write_text('{"schema": 1, "action": "uninstalled"}', encoding="utf-8")
        self.assertTrue(manage_install._has_recoverable_windows_state(win_prefix))

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_temp_marker_cleanup_preserves_appended_note_and_cleans_real_truncations(self):
        resolved_note_prefix = manage_install.prefix_path(self.root / "tmp-appended-note")
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            expected_note = manage_install._expected_install_files(resolved_note_prefix)
            committed_note_bytes = manage_install._encode_marker(
                manage_install._CommittedAction(action="installed", files=expected_note).to_dict()
            )
            pending_bytes = manage_install._encode_marker(manage_install.PENDING_INSTALL_PAYLOAD)

        for case_name in ("empty", "pending_prefix", "committed_prefix", "committed_complete"):
            with self.subTest(disposable_case=case_name):
                self.prefix = self.root / f"tmp-disposable-{case_name}"
                resolved = manage_install.prefix_path(self.prefix)
                if case_name == "empty":
                    sample = b""
                elif case_name == "pending_prefix":
                    sample = pending_bytes[:13]
                else:
                    with patch.dict(os.environ, {"PYTHON": sys.executable}):
                        expected_case = manage_install._expected_install_files(resolved)
                    committed_case = manage_install._encode_marker(
                        manage_install._CommittedAction(action="installed", files=expected_case).to_dict()
                    )
                    sample = committed_case if case_name == "committed_complete" else committed_case[:96]

                win_prefix = manage_install.prefix_path(self.root / f"win-disposable-{case_name}")
                win_base = win_prefix / manage_install.BASE
                win_base.mkdir(parents=True)
                (win_prefix / manage_install.LOCK_NAME).write_text("lock", encoding="utf-8")
                if case_name in {"committed_prefix", "committed_complete"}:
                    with patch.dict(os.environ, {"PYTHON": sys.executable}):
                        win_expected = manage_install._expected_install_files(win_prefix)
                    win_committed_bytes = manage_install._encode_marker(
                        manage_install._CommittedAction(action="installed", files=win_expected).to_dict()
                    )
                    win_sample = win_committed_bytes if case_name == "committed_complete" else win_committed_bytes[:96]
                else:
                    win_sample = sample
                (win_base / f"{manage_install.MARKER_TMP_PREFIX}{'1' * 32}").write_bytes(win_sample)
                with patch.dict(os.environ, {"PYTHON": sys.executable}):
                    self.assertTrue(manage_install._has_recoverable_windows_state(win_prefix))

                self.base.mkdir(parents=True)
                tmp = self.base / f"{manage_install.MARKER_TMP_PREFIX}{'2' * 32}"
                tmp.write_bytes(sample)
                installed = self.manage("install")
                self.assertIn("安装完成", installed.stdout)
                self.assertFalse(tmp.exists())
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")), [])
                self.assertEqual(list((self.base / manage_install.PRESERVED_DIR).glob("*")), [])
                self.assertIn("今日运势", self.run_installed("--version"))
                self.manage("uninstall")

        self.prefix = self.root / "tmp-appended-note"
        self.base.mkdir(parents=True)
        note_payload = committed_note_bytes + b"\n# keep maintenance note\n"
        note_tmp = self.base / f"{manage_install.MARKER_TMP_PREFIX}{'c' * 32}"
        note_tmp.write_bytes(note_payload)

        win_note_prefix = manage_install.prefix_path(self.root / "win-appended-note")
        win_note_base = win_note_prefix / manage_install.BASE
        win_note_base.mkdir(parents=True)
        (win_note_prefix / manage_install.LOCK_NAME).write_text("lock", encoding="utf-8")
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            win_note_expected = manage_install._expected_install_files(win_note_prefix)
        win_note_payload = manage_install._encode_marker(
            manage_install._CommittedAction(action="installed", files=win_note_expected).to_dict()
        ) + b"\n# keep maintenance note\n"
        (win_note_base / f"{manage_install.MARKER_TMP_PREFIX}{'d' * 32}").write_bytes(win_note_payload)
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            self.assertFalse(manage_install._has_recoverable_windows_state(win_note_prefix))

        installed = self.manage("install")
        self.assertIn("安装完成", installed.stdout)
        self.assertFalse(note_tmp.exists())
        (preserved_note,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        self.assertEqual(preserved_note.read_bytes(), note_payload)
        self.assertIn(b"# keep maintenance note", preserved_note.read_bytes())
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")
        self.assertEqual(preserved_note.read_bytes(), note_payload)

        self.prefix = self.root / "tmp-tampered-digest"
        resolved_tampered_prefix = manage_install.prefix_path(self.prefix)
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            tampered_files = dict(manage_install._expected_install_files(resolved_tampered_prefix))
        main_key = f"{manage_install.APP.as_posix()}/main.py"
        main_digest = tampered_files[main_key]
        tampered_files[main_key] = main_digest[:-1] + ("0" if main_digest[-1] != "0" else "1")
        tampered_payload = manage_install._encode_marker(
            manage_install._CommittedAction(action="installed", files=tampered_files).to_dict()
        )
        self.base.mkdir(parents=True)
        tampered_tmp = self.base / f"{manage_install.MARKER_TMP_PREFIX}{'e' * 32}"
        tampered_tmp.write_bytes(tampered_payload)

        win_tampered_prefix = manage_install.prefix_path(self.root / "win-tampered-digest")
        win_tampered_base = win_tampered_prefix / manage_install.BASE
        win_tampered_base.mkdir(parents=True)
        (win_tampered_prefix / manage_install.LOCK_NAME).write_text("lock", encoding="utf-8")
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            win_tampered_files = dict(manage_install._expected_install_files(win_tampered_prefix))
        win_digest = win_tampered_files[main_key]
        win_tampered_files[main_key] = win_digest[:-1] + ("0" if win_digest[-1] != "0" else "1")
        win_tampered_payload = manage_install._encode_marker(
            manage_install._CommittedAction(action="installed", files=win_tampered_files).to_dict()
        )
        (win_tampered_base / f"{manage_install.MARKER_TMP_PREFIX}{'f' * 32}").write_bytes(win_tampered_payload)
        with patch.dict(os.environ, {"PYTHON": sys.executable}):
            self.assertFalse(manage_install._has_recoverable_windows_state(win_tampered_prefix))

        installed_tampered = self.manage("install")
        self.assertIn("安装完成", installed_tampered.stdout)
        self.assertFalse(tampered_tmp.exists())
        (preserved_tampered,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        self.assertEqual(preserved_tampered.read_bytes(), tampered_payload)
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")
        self.assertEqual(preserved_tampered.read_bytes(), tampered_payload)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_committed_install_survives_receipt_read_failure_and_avoids_post_clear_reread(self):
        stop_driver = """
import os
import sys
from scripts import manage_install

orig_rename = manage_install.rename_exclusive

def stop_on_cleanup_move(source, target):
    orig_rename(source, target)
    if target.name.startswith(manage_install.CLEANUP_PREFIX + "installed-"):
        os._exit(73)

manage_install.rename_exclusive = stop_on_cleanup_move
raise SystemExit(manage_install.main())
"""
        self.prefix = self.root / "receipt-chmod"
        interrupted = subprocess.run(
            [sys.executable, "-B", "-c", stop_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(interrupted.returncode, 73, interrupted.stdout + interrupted.stderr)
        committed_marker = self.base / manage_install.COMMITTED_MARKER
        self.assertTrue(committed_marker.is_file())
        receipt = self.base / "receipt.json"

        def restore_receipt_mode(path: Path = receipt) -> None:
            if path.exists():
                path.chmod(0o600)

        self.addCleanup(restore_receipt_mode)
        receipt.chmod(0o000)

        first_retry = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(first_retry.returncode, 1, first_retry.stdout + first_retry.stderr)
        self.assertEqual(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}installed-*")), [])
        self.assertTrue(committed_marker.is_file())

        receipt.chmod(0o600)
        second_retry = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(second_retry.returncode, 0, second_retry.stdout + second_retry.stderr)
        self.assertIn("安装完成", second_retry.stdout)
        self.assertFalse(committed_marker.exists())
        self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
        self.assertIn("今日运势", self.run_installed("--version"))

        duplicate = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(duplicate.returncode, 1, duplicate.stdout + duplicate.stderr)

        self.prefix = self.root / "receipt-eio"
        interrupted_eio = subprocess.run(
            [sys.executable, "-B", "-c", stop_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(interrupted_eio.returncode, 73, interrupted_eio.stdout + interrupted_eio.stderr)
        eio_committed = self.base / manage_install.COMMITTED_MARKER
        self.assertTrue(eio_committed.is_file())

        eio_driver = """
import errno
import sys
from scripts import manage_install

def fail_read_receipt(path):
    raise OSError(errno.EIO, "injected receipt EIO")

manage_install.read_receipt = fail_read_receipt
raise SystemExit(manage_install.main())
"""
        eio_retry = subprocess.run(
            [sys.executable, "-B", "-c", eio_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(eio_retry.returncode, 1, eio_retry.stdout + eio_retry.stderr)
        self.assertTrue(eio_committed.is_file())

        count_driver = """
import sys
from scripts import manage_install

orig_check = manage_install.check_installation
calls = 0

def counted_check(*args, **kwargs):
    global calls
    calls += 1
    return orig_check(*args, **kwargs)

manage_install.check_installation = counted_check
code = manage_install.main()
print(f"CHECK_CALLS={calls}")
raise SystemExit(code)
"""
        final_retry = subprocess.run(
            [sys.executable, "-B", "-c", count_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(final_retry.returncode, 0, final_retry.stdout + final_retry.stderr)
        self.assertIn("安装完成", final_retry.stdout)
        self.assertIn("CHECK_CALLS=1", final_retry.stdout)
        self.assertFalse(eio_committed.exists())
        self.assertFalse((self.base / manage_install.PENDING_INSTALL_MARKER).exists())
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("install", success=False)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_uninstall_retrying_after_interrupted_initial_install_rollback_succeeds(self):
        state_dir = self.base / "state"
        state_dir.mkdir(parents=True, mode=0o700)
        user_file = state_dir / "user.id"
        user_file.write_text("user-identity-sample\n", encoding="utf-8")

        self.interrupt_after_move("install", 2)
        self.assertTrue((self.base / "app").exists())
        self.assertFalse((self.base / "receipt.json").exists())

        stop_after_recovered_driver = """
import os
import sys
from scripts import manage_install

orig_rename = manage_install.rename_exclusive

def stop_on_recovered(source, target):
    orig_rename(source, target)
    if target.name.startswith(manage_install.CLEANUP_PREFIX + "recovered-"):
        os._exit(73)

manage_install.rename_exclusive = stop_on_recovered
raise SystemExit(manage_install.main())
"""
        interrupted_uninstall = subprocess.run(
            [sys.executable, "-B", "-c", stop_after_recovered_driver, "uninstall", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(
            interrupted_uninstall.returncode, 73, interrupted_uninstall.stdout + interrupted_uninstall.stderr
        )
        self.assertFalse((self.base / "app").exists())
        self.assertFalse(self.launcher.exists())
        self.assertFalse((self.base / "receipt.json").exists())
        pending_marker = self.base / manage_install.PENDING_INSTALL_MARKER
        self.assertTrue(pending_marker.is_file())
        self.assertEqual(user_file.read_text(encoding="utf-8"), "user-identity-sample\n")

        retry_uninstall = subprocess.run(
            ["/bin/sh", str(ROOT / "uninstall.sh"), "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(retry_uninstall.returncode, 0, retry_uninstall.stdout + retry_uninstall.stderr)
        self.assertIn("卸载完成", retry_uninstall.stdout)
        self.assertFalse(pending_marker.exists())
        self.assertEqual(list(self.base.glob(f"{manage_install.CLEANUP_PREFIX}*")), [])
        self.assertEqual(user_file.read_text(encoding="utf-8"), "user-identity-sample\n")

        duplicate_uninstall = subprocess.run(
            ["/bin/sh", str(ROOT / "uninstall.sh"), "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(duplicate_uninstall.returncode, 1, duplicate_uninstall.stdout + duplicate_uninstall.stderr)
        self.assertIn("未找到普通安装清单", duplicate_uninstall.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_receipt_only_real_temp_marker_cleans_on_interpreter_change_update(self):
        alt_python = self.root / "alt-python3"
        alt_python.symlink_to(sys.executable)
        env_old = dict(self.env, PYTHON=str(alt_python))

        for mode in ("complete", "truncated"):
            with self.subTest(mode=mode):
                self.prefix = self.root / f"receipt-only-marker-{mode}"
                self.manage("install", env=env_old)

                resolved_prefix = manage_install.prefix_path(self.prefix)
                with patch.dict(os.environ, {"PYTHON": str(alt_python)}):
                    expected_old = manage_install._expected_install_files(resolved_prefix)
                with patch.dict(os.environ, {"PYTHON": sys.executable}):
                    expected_new = manage_install._expected_install_files(resolved_prefix)
                launcher_key = manage_install.LAUNCHER.as_posix()
                self.assertNotEqual(expected_old[launcher_key], expected_new[launcher_key])

                payload_bytes = manage_install._encode_marker(
                    manage_install._CommittedAction(action="installed", files=expected_old).to_dict()
                )
                marker_sample = payload_bytes if mode == "complete" else payload_bytes[:140]
                tmp = self.base / f"{manage_install.MARKER_TMP_PREFIX}{'7' * 32}"
                tmp.write_bytes(marker_sample)

                updated = self.manage("update")
                self.assertNotIn("临时标记文件内容异常", updated.stderr)
                self.assertNotIn("已保留至", updated.stderr)
                self.assertFalse(tmp.exists())
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")), [])
                self.assertEqual(list((self.base / manage_install.PRESERVED_DIR).glob("*")), [])
                self.assertIn("今日运势", self.run_installed("--version"))
                self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_loaded_dispatcher_survives_flat_rollback_only_with_verified_old_package(self):
        self.install_previous_release()
        golden = self.run_installed("--full", "--plain", "--date", "2026-11-08")
        entry = self.base / "app/main.py"
        prefix = manage_install.prefix_path(self.prefix)
        receipt = self.base / "receipt.json"
        dispatcher = self.root / "loaded.py"
        retire = manage_install.retire_change

        def fail_backup(*args, **kwargs):
            if kwargs.get("keep_backup"):
                dispatcher.write_bytes(entry.read_bytes())
                raise OSError("rollback after dispatch")
            return retire(*args, **kwargs)

        with patch.dict(os.environ, self.env), patch.object(manage_install, "retire_change", fail_backup):
            with self.assertRaisesRegex(manage_install.InstallError, "rollback after dispatch"):
                manage_install.update(prefix)
        self.assertFalse((entry.parent / "releases").exists())
        self.assertEqual(dispatcher.read_bytes(), manage_install._trampoline_bytes())

        # Resume the exact dispatcher bytes read just before the rollback,
        # with the original path in __file__ and an isolated interpreter.
        def resume():
            return subprocess.run(
                [sys.executable, "-I", "-B", "-c",
                 "import sys; src=sys.argv.pop(1); __file__=sys.argv.pop(1); "
                 "exec(compile(open(src, 'rb').read(), __file__, 'exec'))",
                 str(dispatcher), str(entry), "--full", "--plain", "--date", "2026-11-08"],
                env=dict(self.env, DAILY_FORTUNE_HOME=str(self.base / "state")),
                text=True, capture_output=True, timeout=15,
            )

        result = resume()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, golden)
        original = receipt.read_bytes()
        receipt.write_bytes(manage_install.receipt_bytes({
            **manage_install.read_receipt(receipt),
            **{key: manage_install.digest(raw) for key, raw in manage_install.application_payloads().items()},
        }))
        self.assertIn("程序文件缺失或不完整", resume().stderr)
        receipt.write_bytes(original)
        with (entry.parent / "daily_fortune/cli.py").open("a", encoding="utf-8") as stream:
            stream.write("\n# modified\n")
        self.assertIn("程序文件缺失或不完整", resume().stderr)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_from_previous_release_keeps_app_available_at_every_switch_step(self):
        self.install_previous_release()
        self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")

        probe_driver = """
import subprocess
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
launcher = prefix / manage_install.LAUNCHER
app_main = prefix / manage_install.APP / "main.py"
receipt = prefix / manage_install.RECEIPT
tx_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
swap_steps = 0
move_steps = 0
in_switch = False

def assert_live_available(stage):
    assert app_main.is_file(), f"main.py missing at {stage}"
    assert launcher.is_file(), f"launcher missing at {stage}"
    assert receipt.is_file(), f"receipt missing at {stage}"
    proc = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"launcher failed ({proc.returncode}) at {stage}: {proc.stderr}"
    assert "今日运势" in proc.stdout, f"unexpected version output at {stage}: {proc.stdout!r}"

def wrapped_swap(source, target):
    global swap_steps
    if in_switch:
        assert_live_available(f"before_swap:{Path(target).name}")
    orig_swap(source, target)
    swap_steps += 1
    if in_switch:
        assert_live_available(f"after_swap:{Path(target).name}")

def wrapped_rename(source, target):
    global in_switch, move_steps
    if in_switch:
        assert_live_available(f"before_move:{Path(target).name}")
    orig_rename(source, target)
    if Path(target) == tx_dir:
        in_switch = True
    elif in_switch:
        move_steps += 1
        assert_live_available(f"after_move:{Path(target).name}")

manage_install.rename_swap = wrapped_swap
manage_install.rename_exclusive = wrapped_rename
code = manage_install.main()
print(f"SWAP_STEPS={swap_steps} MOVE_STEPS={move_steps}")
raise SystemExit(code)
"""
        updated = subprocess.run(
            [sys.executable, "-B", "-c", probe_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertIn("更新完成", updated.stdout)
        self.assertRegex(updated.stdout, r"SWAP_STEPS=3 MOVE_STEPS=6\b")
        expected_version = subprocess.check_output(
            [sys.executable, "-I", "-B", str(ROOT / "main.py"), "--version"], env=self.env, text=True,
        )
        self.assertEqual(self.run_installed("--version"), expected_version)
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_migrated_flat_modules_remain_manifest_checked_until_uninstall(self):
        self.install_previous_release()
        receipt = self.base / "receipt.json"
        package = self.base / "app/daily_fortune"
        before = {
            path.relative_to(self.prefix).as_posix(): manage_install.digest(path.read_bytes())
            for path in package.iterdir()
        }
        self.manage("update")
        current = receipt.read_bytes()
        manifest = json.loads(current)
        self.assertEqual(manifest["schema"], 2)
        self.assertEqual(
            {k: v for k, v in manifest["files"].items() if (self.prefix / k).parent == package},
            before,
        )
        self.assertTrue(any("/releases/" in k for k in manifest["files"]))

        # Schema 1 still rejects a mixture of flat and versioned modules.
        receipt.write_text(json.dumps(dict(manifest, schema=1)), encoding="utf-8")
        self.assertIn("清单格式不受支持", self.manage("update", success=False).stderr)
        receipt.write_bytes(current)
        module = package / "render.py"
        original = module.read_bytes()
        edited = original + b"\n# keep local changes\n"
        module.write_bytes(edited)
        for action in ("update", "uninstall"):
            rejected = self.manage(action, success=False)
            self.assertIn("render.py", rejected.stderr)
            self.assertEqual(module.read_bytes(), edited)
            self.assertEqual(receipt.read_bytes(), current)
            self.assertEqual(self.run_installed("--version").strip(), CURRENT)
        module.write_bytes(original)
        self.manage("uninstall")
        self.assertFalse(package.parent.exists())

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_unsupported_exchange_or_metadata_never_vacates_entry_points(self):
        orig_swap = manage_install.rename_swap
        orig_copy = manage_install._copy_file_metadata
        orig_rename = manage_install.rename_exclusive

        def check_abort(slot: Path, fail_metadata: bool) -> None:
            self.prefix = self.root / f"unsupported-{slot.name}-{fail_metadata}"
            self.install_previous_release()
            prefix = manage_install.prefix_path(self.prefix)
            blocked = prefix / slot
            old_files = manage_install.check_installation(prefix)
            failures: list[Path] = []
            moved_out: list[Path] = []

            def copy_metadata(source, target):
                if fail_metadata and source == blocked:
                    failures.append(source)
                    raise OSError(errno.ENOTSUP, "metadata unavailable")
                orig_copy(source, target)

            def exchange(source, target):
                if not fail_metadata and target == blocked:
                    failures.append(target)
                    raise OSError(errno.ENOTSUP, "exchangedata unavailable")
                orig_swap(source, target)

            def record_move(source, target):
                if source in (prefix / manage_install.LAUNCHER, prefix / manage_install.APP / "main.py"):
                    moved_out.append(source)
                orig_rename(source, target)

            with (
                patch.dict(os.environ, {"PYTHON": sys.executable}),
                patch.object(manage_install, "rename_swap", side_effect=OSError(errno.ENOTSUP, "no swap")),
                patch.object(manage_install, "_copy_file_metadata", side_effect=copy_metadata),
                patch.object(manage_install, "_exchange_data", side_effect=exchange),
                patch.object(manage_install, "rename_exclusive", side_effect=record_move),
                redirect_stderr(io.StringIO()),
                self.assertRaisesRegex(manage_install.InstallError, "已恢复原版本"),
            ):
                manage_install.update(prefix)
            self.assertEqual(failures, [blocked])
            self.assertEqual(moved_out, [])
            self.assertEqual(manage_install.check_installation(prefix), old_files)
            self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
            self.manage("uninstall")

        for slot in (manage_install.LAUNCHER, manage_install.APP / "main.py"):
            for fail_metadata in (False, True):
                with self.subTest(slot=slot.name, fail_metadata=fail_metadata):
                    check_abort(slot, fail_metadata)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_swap_crash_recovery_and_fallback_launcher_wait(self):
        import time

        self.prefix = self.root / "versioned-s2-and-recovery"
        self.install_previous_release()
        stop_driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_app_main = prefix / manage_install.APP / "main.py"
orig_swap = manage_install.rename_swap

def stop_after_main_swap(source, target):
    orig_swap(source, target)
    if Path(target) == live_app_main:
        os._exit(73)

manage_install.rename_swap = stop_after_main_swap
raise SystemExit(manage_install.main())
"""
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", stop_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        self.assertTrue((self.base / "app/main.py").is_file())
        self.assertTrue(self.launcher.is_file())
        self.assertTrue((self.base / "receipt.json").is_file())
        self.assertIn("今日运势", self.run_installed("--version"))
        preserved_note_target = next((self.base / "app/releases").iterdir()) / "s2-note.txt"
        preserved_note_target.write_text("keep s2 note", encoding="utf-8")

        recovered = self.manage("update")
        self.assertIn("已恢复上次未完成", recovered.stdout)
        self.assertIn("更新完成", recovered.stdout)
        self.assertIn(".preserved-from-live-app", recovered.stderr)
        (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        preserved_notes = list(preserved_dir.glob(".preserved-from-live-app/releases/*/s2-note.txt"))
        self.assertEqual(len(preserved_notes), 1)
        self.assertEqual(preserved_notes[0].read_text(encoding="utf-8"), "keep s2 note")
        self.assertIn("今日运势", self.run_installed("--version"))
        self.manage("uninstall")
        self.assertEqual(preserved_notes[0].read_text(encoding="utf-8"), "keep s2 note")

        self.prefix = self.root / "enotsup-fallback"
        self.install_previous_release()
        enotsup_driver = """
import errno
import sys
from scripts import manage_install

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

manage_install._exchange_data = manage_install.rename_swap
manage_install.rename_swap = unsupported_swap
raise SystemExit(manage_install.main())
"""
        fallback_upd = subprocess.run(
            [sys.executable, "-B", "-c", enotsup_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(fallback_upd.returncode, 0, fallback_upd.stdout + fallback_upd.stderr)
        self.assertIn("更新完成", fallback_upd.stdout)
        expected_version = subprocess.check_output(
            [sys.executable, "-I", "-B", str(ROOT / "main.py"), "--version"], env=self.env, text=True,
        )
        self.assertEqual(self.run_installed("--version"), expected_version)

        syntax = subprocess.run(
            ["/bin/sh", "-n", str(self.launcher)],
            capture_output=True, text=True, env=self.env, timeout=15,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        live_app = self.base / "app"
        held_app = self.root / "held-app"
        live_app.rename(held_app)
        try:
            started = time.monotonic()
            missing = subprocess.run(
                [str(self.launcher), "--version"],
                capture_output=True, text=True, env=self.env, timeout=15,
            )
            elapsed = time.monotonic() - started
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("main.py", missing.stderr)
            self.assertLess(elapsed, 1.0)
        finally:
            if held_app.exists() and not live_app.exists():
                held_app.rename(live_app)
        self.manage("uninstall")

    def _copy_source_tree(self, destination: Path) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "main.py", destination / "main.py")
        shutil.copytree(
            ROOT / "daily_fortune",
            destination / "daily_fortune",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copytree(
            ROOT / "scripts",
            destination / "scripts",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for name in ("install.sh", "update.sh", "uninstall.sh"):
            shutil.copy2(ROOT / name, destination / name)
        return destination

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_module_addition_only_update_recovers_from_all_interruptions(self):
        source_add = self._copy_source_tree(self.root / "source-module-add")
        (source_add / "daily_fortune/optional_detail.py").write_text(
            'DETAIL = "optional module for update recovery"\n',
            encoding="utf-8",
        )
        add_manager = source_add / "scripts/manage_install.py"
        expected_version = subprocess.check_output(
            [sys.executable, "-I", "-B", str(source_add / "main.py"), "--version"],
            env=self.env,
            text=True,
        )

        # Control: module-addition-only upgrade and uninstall preserve user state.
        self.prefix = self.root / "mod-add-control"
        self.manage("install")
        self.run_installed("--plain")
        user_id_before = (self.base / "state/user-id").read_bytes()
        control_upd = self.manage("update", manager=add_manager)
        self.assertIn("更新完成", control_upd.stdout)
        self.assertEqual(len(list((self.base / "app/releases").glob("*/daily_fortune/optional_detail.py"))), 1)
        self.assertEqual(self.run_installed("--version"), expected_version)
        self.assertEqual((self.base / "state/user-id").read_bytes(), user_id_before)
        self.manage("uninstall")
        self.assertEqual((self.base / "state/user-id").read_bytes(), user_id_before)

        live_interrupt_driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
pending_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
target_ops = int(sys.argv.pop(1))
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
in_live = False
live_ops = 0

def on_live_op():
    global live_ops
    live_ops += 1
    if live_ops == target_ops:
        os._exit(73)

def wrapped_rename(source, target):
    global in_live
    orig_rename(source, target)
    if Path(target) == pending_dir:
        in_live = True
        if target_ops == 0:
            os._exit(73)
        return
    if in_live:
        on_live_op()

def wrapped_swap(source, target):
    orig_swap(source, target)
    if in_live:
        on_live_op()

manage_install.rename_exclusive = wrapped_rename
manage_install.rename_swap = wrapped_swap
raise SystemExit(manage_install.main())
"""
        recovery_interrupt_driver = """
import os
import sys
from scripts import manage_install

target_ops = int(sys.argv.pop(1))
orig_exec = manage_install._execute_recovery_ops
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
in_recovery = False
recovery_ops = 0

def record_op():
    global recovery_ops
    recovery_ops += 1
    if recovery_ops == target_ops:
        os._exit(73)

def wrapped_exec(ops, **kwargs):
    global in_recovery
    in_recovery = True
    try:
        return orig_exec(ops, **kwargs)
    finally:
        in_recovery = False

def wrapped_rename(source, target):
    orig_rename(source, target)
    if in_recovery:
        record_op()

def wrapped_swap(source, target):
    orig_swap(source, target)
    if in_recovery:
        record_op()

manage_install._execute_recovery_ops = wrapped_exec
manage_install.rename_exclusive = wrapped_rename
manage_install.rename_swap = wrapped_swap
raise SystemExit(manage_install.main())
"""
        # Versioned live interruptions and recovery interruptions across all 3 entrypoints.
        for live_op in range(0, 5):
            for followup in ("update", "install", "uninstall"):
                with self.subTest(live_op=live_op, followup=followup):
                    self.prefix = self.root / f"mod-add-live-{live_op}-{followup}"
                    self.manage("install")
                    self.run_installed("--plain")
                    (old_rid_dir,) = (self.base / "app/releases").iterdir()
                    crashed = subprocess.run(
                        [
                            sys.executable, "-B", "-c", live_interrupt_driver,
                            str(live_op), "update", "--prefix", str(self.prefix),
                        ],
                        cwd=source_add, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    new_rid_dirs = [
                        d for d in (self.base / "app/releases").iterdir() if d != old_rid_dir
                    ]
                    if live_op >= 1:
                        self.assertEqual(len(new_rid_dirs), 1)
                        (new_rid_dirs[0] / "user-note.txt").write_text("keep note", encoding="utf-8")

                    resumed = self.manage(
                        followup,
                        success=(followup != "install"),
                        manager=add_manager if followup == "update" else MANAGER,
                    )
                    self.assertIn("已恢复上次未完成", resumed.stdout)
                    self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*/.preserved-from-app")), [])
                    if live_op >= 1:
                        (preserved,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                        preserved_notes = list(preserved.glob(".preserved-from-live-app/releases/*/user-note.txt"))
                        self.assertEqual(len(preserved_notes), 1)
                        self.assertEqual(preserved_notes[0].read_text(encoding="utf-8"), "keep note")
                    if followup == "update":
                        self.assertIn("更新完成", resumed.stdout)
                        self.assertEqual(len(list((self.base / "app/releases").glob("*/daily_fortune/optional_detail.py"))), 1)
                        self.manage("uninstall")
                    elif followup == "uninstall":
                        self.assertIn("卸载完成", resumed.stdout)
                        self.assertFalse((self.base / "app").exists())
                        self.assertTrue((self.base / "state/user-id").is_file())
                    else:
                        self.assertEqual((self.base / "app/releases" / old_rid_dir.name / "daily_fortune/__init__.py").is_file(), True)
                        self.assertFalse((self.base / "app/releases" / old_rid_dir.name / "daily_fortune/optional_detail.py").exists())
                        self.assertIn("同日诸元未变", self.run_installed())
                        self.manage("uninstall")

        for r_op in range(1, 5):
            for followup in ("update", "install", "uninstall"):
                with self.subTest(recovery_op=r_op, followup=followup):
                    self.prefix = self.root / f"mod-add-rec-{r_op}-{followup}"
                    self.manage("install")
                    self.run_installed("--plain")
                    crashed = subprocess.run(
                        [
                            sys.executable, "-B", "-c", live_interrupt_driver,
                            "4", "update", "--prefix", str(self.prefix),
                        ],
                        cwd=source_add, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    rec_crashed = subprocess.run(
                        [
                            sys.executable, "-B", "-c", recovery_interrupt_driver,
                            str(r_op), "update", "--prefix", str(self.prefix),
                        ],
                        cwd=source_add, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(rec_crashed.returncode, 73, rec_crashed.stdout + rec_crashed.stderr)
                    resumed = self.manage(
                        followup,
                        success=(followup != "install"),
                        manager=add_manager if followup == "update" else MANAGER,
                    )
                    self.assertIn("已恢复上次未完成", resumed.stdout)
                    self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")), [])
                    if followup == "update":
                        self.assertIn("更新完成", resumed.stdout)
                        self.manage("uninstall")
                    elif followup == "uninstall":
                        self.assertIn("卸载完成", resumed.stdout)
                    else:
                        self.assertIn("同日诸元未变", self.run_installed())
                        self.manage("uninstall")

        # Synthetic legacy-to-legacy S2 and S3-half for both module-addition and module-removal.
        old_release = self.root / "legacy-old-release"
        with ZipFile(MACOS_FIXTURE) as archive:
            archive.extractall(old_release)
        for kind in ("addition", "removal"):
            for state in ("S2", "S3-half"):
                for followup in ("update", "install", "uninstall"):
                    with self.subTest(legacy_kind=kind, state=state, followup=followup):
                        self.prefix = self.root / f"legacy-mod-{kind}-{state}-{followup}"
                        resolved_prefix = manage_install.prefix_path(self.prefix)
                        self.manage("install", manager=old_release / "scripts/manage_install.py")
                        self.run_installed("--plain")
                        receipt_path = self.base / "receipt.json"
                        base_files = manage_install.read_receipt(receipt_path)
                        extra_rel = f"{manage_install.APP.as_posix()}/daily_fortune/optional_detail.py"
                        extra_bytes = b"EXTRA = 1\n"
                        extra_hash = manage_install.digest(extra_bytes)
                        if kind == "addition":
                            old_files = dict(base_files)
                            new_files = dict(base_files)
                            new_files[extra_rel] = extra_hash
                            extra_target = self.prefix / extra_rel
                            if state == "S2":
                                (self.base / "app").rename(self.root / f"tmp-old-{kind}-{state}-{followup}")
                                shutil.copytree(self.root / f"tmp-old-{kind}-{state}-{followup}", self.base / "app")
                                extra_target.write_bytes(extra_bytes)
                                receipt_path.write_bytes(manage_install.receipt_bytes(old_files))
                                pending = self.base / manage_install.TRANSACTION
                                (pending / "new").mkdir(parents=True)
                                (self.root / f"tmp-old-{kind}-{state}-{followup}").rename(pending / "new/app")
                                (pending / "new/receipt.json").write_bytes(manage_install.receipt_bytes(new_files))
                            else:
                                pending = self.base / manage_install.TRANSACTION
                                (pending / "new").mkdir(parents=True)
                                shutil.copytree(self.base / "app", pending / "app")
                                (pending / extra_rel.removeprefix(f"{manage_install.BASE.as_posix()}/")).write_bytes(extra_bytes)
                                (pending / "receipt.json").write_bytes(manage_install.receipt_bytes(new_files))
                        else:
                            (self.prefix / extra_rel).write_bytes(extra_bytes)
                            old_files = dict(base_files)
                            old_files[extra_rel] = extra_hash
                            receipt_path.write_bytes(manage_install.receipt_bytes(old_files))
                            new_files = dict(base_files)
                            pending = self.base / manage_install.TRANSACTION
                            (pending / "new").mkdir(parents=True)
                            if state == "S2":
                                shutil.copytree(self.base / "app", pending / "new/app")
                                (self.prefix / extra_rel).unlink()
                                (pending / "new/receipt.json").write_bytes(manage_install.receipt_bytes(new_files))
                            else:
                                shutil.copytree(self.base / "app", pending / "app")
                                (pending / extra_rel.removeprefix(f"{manage_install.BASE.as_posix()}/")).unlink()
                                (pending / "receipt.json").write_bytes(manage_install.receipt_bytes(new_files))
                        journal = manage_install._Journal(old_files=old_files, new_files=new_files)
                        (pending / manage_install.JOURNAL).write_text(
                            json.dumps(journal.to_dict(), ensure_ascii=False),
                            encoding="utf-8",
                        )
                        if state == "S2":
                            self.assertEqual(manage_install._slot_version(self.base / "app", Path("app"), old_files, new_files), "new")
                            self.assertEqual(manage_install._slot_version(pending / "new/app", Path("app"), old_files, new_files), "old")
                        else:
                            self.assertEqual(manage_install._slot_version(self.base / "app", Path("app"), old_files, new_files), "old")
                            self.assertEqual(manage_install._slot_version(pending / "app", Path("app"), old_files, new_files), "new")

                        resumed = self.manage(followup, success=(followup != "install"))
                        self.assertIn("已恢复上次未完成", resumed.stdout)
                        self.assertFalse(pending.exists())
                        if followup == "update":
                            self.assertIn("更新完成", resumed.stdout)
                            self.manage("uninstall")
                        elif followup == "uninstall":
                            self.assertIn("卸载完成", resumed.stdout)
                            self.assertFalse((self.base / "app").exists())
                        else:
                            self.assertEqual(manage_install.check_installation(resolved_prefix), old_files)
                            self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_legacy_s2_fallback_recovery_uses_journal_slots_without_evacuate_dirs(self):
        old_release = self.root / "legacy-s2-old"
        with ZipFile(MACOS_FIXTURE) as archive:
            archive.extractall(old_release)

        def build_legacy_s2_prefix(name: str) -> tuple[dict[str, str], dict[str, str]]:
            self.prefix = self.root / name
            self.manage("install", manager=old_release / "scripts/manage_install.py")
            self.run_installed("--plain")
            receipt_path = self.base / "receipt.json"
            old_files = manage_install.read_receipt(receipt_path)
            pending = self.base / manage_install.TRANSACTION
            (pending / "new").mkdir(parents=True)
            shutil.copytree(self.base / "app", pending / "new/app")
            content_file = self.base / "app/daily_fortune/content.py"
            new_content = content_file.read_bytes() + b"\n# s2 new marker\n"
            content_file.write_bytes(new_content)
            new_files = dict(old_files)
            new_files[f"{manage_install.APP.as_posix()}/daily_fortune/content.py"] = manage_install.digest(new_content)
            (pending / "new/receipt.json").write_bytes(manage_install.receipt_bytes(new_files))
            journal = manage_install._Journal(old_files=old_files, new_files=new_files)
            (pending / manage_install.JOURNAL).write_text(
                json.dumps(journal.to_dict(), ensure_ascii=False),
                encoding="utf-8",
            )
            return old_files, new_files

        old_files_0, _ = build_legacy_s2_prefix("s2-fallback-complete")
        enotsup_recover_driver = """
import errno
import os
import sys
from scripts import manage_install

stop_move = int(sys.argv.pop(1))
orig_rename = manage_install.rename_exclusive
moves = 0

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def stop_rename(source, target):
    global moves
    orig_rename(source, target)
    moves += 1
    if stop_move > 0 and moves == stop_move:
        os._exit(73)

manage_install._exchange_data = manage_install.rename_swap
manage_install.rename_swap = unsupported_swap
manage_install.rename_exclusive = stop_rename
raise SystemExit(manage_install.main())
"""
        done_clean = subprocess.run(
            [sys.executable, "-B", "-c", enotsup_recover_driver, "0", "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(done_clean.returncode, 0, done_clean.stdout + done_clean.stderr)
        self.assertIn("已恢复上次未完成", done_clean.stdout)
        self.assertIn("更新完成", done_clean.stdout)
        self.assertEqual(list(self.prefix.rglob(".evacuate-*")), [])
        self.assertEqual(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")), [])
        self.manage("uninstall")

        for stop_move in (1, 2):
            for followup in ("update", "install", "uninstall"):
                with self.subTest(stop_move=stop_move, followup=followup):
                    old_files, _ = build_legacy_s2_prefix(f"s2-fallback-m{stop_move}-{followup}")
                    user_id_before = (self.base / "state/user-id").read_bytes()
                    crashed = subprocess.run(
                        [
                            sys.executable, "-B", "-c", enotsup_recover_driver,
                            str(stop_move), "update", "--prefix", str(self.prefix),
                        ],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    self.assertEqual(list(self.prefix.rglob(".evacuate-*")), [])
                    pending = self.base / manage_install.TRANSACTION
                    if stop_move == 1:
                        self.assertTrue((pending / "app").is_dir())
                        self.assertTrue((self.base / "app").is_dir())
                    else:
                        self.assertTrue((pending / "app").is_dir())
                        self.assertFalse((self.base / "app").exists())

                    resumed = self.manage(followup, success=(followup != "install"))
                    self.assertIn("已恢复上次未完成", resumed.stdout)
                    self.assertFalse(pending.exists())
                    self.assertEqual(list(self.prefix.rglob(".evacuate-*")), [])
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")), [])
                    self.assertEqual((self.base / "state/user-id").read_bytes(), user_id_before)
                    if followup == "update":
                        self.assertIn("更新完成", resumed.stdout)
                        self.manage("uninstall")
                    elif followup == "uninstall":
                        self.assertIn("卸载完成", resumed.stdout)
                    else:
                        self.assertEqual(
                            manage_install.check_installation(manage_install.prefix_path(self.prefix)),
                            old_files,
                        )
                        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_update_maintains_zero_downtime_without_rename_swap_and_on_windows_layout(self):
        probe_driver = """
import errno
import subprocess
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
launcher = prefix / manage_install.LAUNCHER
app_main = prefix / manage_install.APP / "main.py"
receipt = prefix / manage_install.RECEIPT
tx_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
old_expected = sys.argv.pop(1)
new_expected = sys.argv.pop(1)
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
in_switch = False
main_cutover = False
receipt_gap = False
probes = 0
exchanges = []
receipt_gap_probes = 0

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def assert_boundary(stage):
    global probes
    assert app_main.is_file(), f"main.py missing at {stage}"
    assert launcher.is_file(), f"launcher missing at {stage}"
    assert receipt.is_file() == (not receipt_gap), f"unexpected receipt at {stage}"
    proc = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"launcher rc={proc.returncode} at {stage}: {proc.stderr}"
    expected = new_expected if main_cutover else old_expected
    assert proc.stdout.strip() == expected, f"unexpected output at {stage}: {proc.stdout!r} != {expected!r}"
    probes += 1

def wrapped_exchange(source, target):
    global main_cutover
    assert in_switch and target in (launcher, app_main), target
    assert_boundary(f"before_exchange:{target.name}")
    # APFS has renamex_np. Use it to exercise the fallback exchange protocol.
    orig_swap(source, target)
    exchanges.append(target)
    if target == app_main:
        main_cutover = True
    assert_boundary(f"after_exchange:{target.name}")

def wrapped_rename(source, target):
    global in_switch, main_cutover, receipt_gap, receipt_gap_probes
    if in_switch:
        assert_boundary(f"before_rename:{target.name}")
        assert source not in (launcher, app_main), source
    orig_rename(source, target)
    if target == tx_dir:
        in_switch = True
    elif in_switch:
        if source.parent == app_main.parent / "releases" and target.is_relative_to(tx_dir):
            main_cutover = True
        if source == receipt:
            receipt_gap = True
            receipt_gap_probes += 1
        elif target == receipt:
            receipt_gap = False
        assert_boundary(f"after_rename:{target.name}")

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = wrapped_exchange
manage_install.rename_exclusive = wrapped_rename
code = manage_install.main()
assert not receipt_gap and receipt_gap_probes == 1, receipt_gap_probes
print(f"PROBES={probes}")
print(f"MAIN_EXCHANGES={exchanges.count(app_main)}")
print(f"LAUNCHER_EXCHANGES={exchanges.count(launcher)}")
raise SystemExit(code)
"""
        expected_v1 = CURRENT
        # A. Real 1.5.0 -> current with ENOTSUP.
        self.prefix = self.root / "zero-downtime-150-to-161"
        self.install_previous_release()
        upd_150 = subprocess.run(
            [
                sys.executable, "-B", "-c", probe_driver,
                "今日运势 1.5.0", expected_v1,
                "update", "--prefix", str(self.prefix),
            ],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(upd_150.returncode, 0, upd_150.stdout + upd_150.stderr)
        self.assertIn("更新完成", upd_150.stdout)
        self.assertIn("PROBES=18", upd_150.stdout)
        self.assertIn("MAIN_EXCHANGES=1", upd_150.stdout)
        self.assertIn("LAUNCHER_EXCHANGES=1", upd_150.stdout)
        compile((self.base / "app/main.py").read_text(encoding="utf-8"), str(self.base / "app/main.py"), "exec")
        sh_check = subprocess.run(["/bin/sh", "-n", str(self.launcher)], capture_output=True, text=True, timeout=15)
        self.assertEqual(sh_check.returncode, 0, sh_check.stderr)
        self.manage("uninstall")

        # B. Real current -> next (launcher unchanged AND launcher replaced).
        source_162 = self._copy_source_tree(self.root / "source-162")
        (source_162 / "daily_fortune/__init__.py").write_text(
            (ROOT / "daily_fortune/__init__.py").read_text(encoding="utf-8").replace(__version__, NEXT_VERSION),
            encoding="utf-8",
        )
        alt_python_1 = self.root / "alt-python-1"
        alt_python_2 = self.root / "alt-python-2"
        alt_python_1.symlink_to(sys.executable)
        alt_python_2.symlink_to(sys.executable)
        for launcher_changes in (False, True):
            with self.subTest(launcher_changes=launcher_changes):
                self.prefix = self.root / f"zero-downtime-161-to-162-{launcher_changes}"
                env_install = dict(self.env, PYTHON=str(alt_python_1))
                env_update = dict(self.env, PYTHON=str(alt_python_2 if launcher_changes else alt_python_1))
                self.manage("install", env=env_install)
                upd_162 = subprocess.run(
                    [
                        sys.executable, "-B", "-c", probe_driver,
                        expected_v1, NEXT,
                        "update", "--prefix", str(self.prefix),
                    ],
                    cwd=source_162, env=env_update, text=True, capture_output=True, timeout=60,
                )
                self.assertEqual(upd_162.returncode, 0, upd_162.stdout + upd_162.stderr)
                expected_probes = "PROBES=14" if launcher_changes else "PROBES=10"
                self.assertIn(expected_probes, upd_162.stdout)
                self.assertIn("MAIN_EXCHANGES=0", upd_162.stdout)
                self.assertIn(f"LAUNCHER_EXCHANGES={int(launcher_changes)}", upd_162.stdout)
                self.assertEqual(self.run_installed("--version").strip(), NEXT)
                self.manage("uninstall")

        # Crash inside the receipt.json hand-off gap on current -> next under ENOTSUP:
        # external launcher invocations must still succeed BEFORE recovery runs.
        self.prefix = self.root / "zero-downtime-receipt-gap-crash"
        self.manage("install", env=dict(self.env, PYTHON=str(alt_python_1)))
        gap_crash_driver = """
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
receipt = prefix / manage_install.RECEIPT
orig_rename = manage_install.rename_exclusive

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def crash_on_receipt_evict(source, target):
    orig_rename(source, target)
    if Path(source) == receipt:
        os._exit(73)

manage_install.rename_swap = unsupported_swap
manage_install.rename_exclusive = crash_on_receipt_evict
raise SystemExit(manage_install.main())
"""
        gap_crashed = subprocess.run(
            [sys.executable, "-B", "-c", gap_crash_driver, "update", "--prefix", str(self.prefix)],
            cwd=source_162, env=dict(self.env, PYTHON=str(alt_python_1)), text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(gap_crashed.returncode, 73, gap_crashed.stdout + gap_crashed.stderr)
        self.assertFalse((self.prefix / manage_install.RECEIPT).exists())
        during_gap = subprocess.run(
            [str(self.launcher), "--version"],
            env=dict(self.env, PYTHON=str(alt_python_1)), text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(during_gap.returncode, 0, during_gap.stdout + during_gap.stderr)
        self.assertEqual(during_gap.stdout, NEXT + "\n")
        recovered_162 = self.manage("update", manager=source_162 / "scripts/manage_install.py", env=dict(self.env, PYTHON=str(alt_python_1)))
        self.assertIn("已恢复上次未完成", recovered_162.stdout)
        self.assertIn("更新完成", recovered_162.stdout)
        self.assertEqual(self.run_installed("--version").strip(), NEXT)
        self.manage("uninstall")

        # C. Windows layout simulation: 1.6.0 fixture -> current -> next.
        win_fixture = self.root / "win-160-fixture"
        with ZipFile(ROOT / "tests/fixtures/daily-fortune-1.6.0-windows.zip") as archive:
            archive.extractall(win_fixture)
        win_prefix = manage_install.prefix_path(self.root / "win-layout-zero-downtime")
        win_base = Path()
        win_app = Path("app")
        win_state = Path("state")
        win_receipt = Path("receipt.json")
        win_launcher = Path("bin/daily-fortune.cmd")
        with patch.multiple(
            manage_install,
            WINDOWS=True,
            COMMAND="daily-fortune",
            BASE=win_base,
            APP=win_app,
            STATE=win_state,
            RECEIPT=win_receipt,
            LAUNCHER=win_launcher,
            INSTALL_SCRIPT=".\\install.ps1",
            installation_lock=lambda _prefix: nullcontext(),
            check_removable=lambda _path: None,
        ):
            def win_verify(command, env=None):
                cmd_path = Path(command[0])
                if cmd_path.suffix == ".cmd":
                    return (
                        subprocess.check_output(
                            [sys.executable, "-I", "-B", str(win_prefix / "app/main.py"), *command[1:]],
                            env=env,
                            text=True,
                        )
                    )
                return subprocess.check_output(command, env=env, text=True)

            with patch.object(manage_install, "verify_command", side_effect=win_verify):
                (win_prefix / "bin").mkdir(parents=True)
                (win_prefix / win_state).mkdir(parents=True)
                (win_prefix / manage_install.LOCK_NAME).write_bytes(b"")
                (win_prefix / "app/daily_fortune").mkdir(parents=True)
                shutil.copy2(win_fixture / "main.py", win_prefix / "app/main.py")
                for py_file in sorted((win_fixture / "daily_fortune").glob("*.py")):
                    shutil.copy2(py_file, win_prefix / "app/daily_fortune" / py_file.name)
                with patch.object(sys, "executable", str(alt_python_1)):
                    win_old_cmd = manage_install.launcher_bytes(win_prefix)
                (win_prefix / win_launcher).write_bytes(win_old_cmd)
                win_old_files = {
                    p.relative_to(win_prefix).as_posix(): manage_install.digest(p.read_bytes())
                    for p in sorted((win_prefix / "app").rglob("*.py"))
                }
                win_old_files[win_launcher.as_posix()] = manage_install.digest(win_old_cmd)
                (win_prefix / win_receipt).write_bytes(manage_install.receipt_bytes(win_old_files))

                win_tx = win_prefix / manage_install.TRANSACTION
                orig_rename = manage_install.rename_exclusive
                win_main = win_prefix / "app/main.py"
                win_cmd = win_prefix / win_launcher
                live_receipt = win_prefix / win_receipt

                def check_win_update(source_root, old_version, new_version, expected_exchanges):
                    old_cmd = win_cmd.read_bytes()
                    new_cmd = manage_install.launcher_bytes(win_prefix)
                    in_switch = False
                    main_cutover = False
                    receipt_gap = False
                    exchanges: list[Path] = []
                    gap_versions: list[str] = []
                    probes = 0

                    def assert_win_available(stage: str) -> None:
                        nonlocal probes
                        self.assertTrue(win_main.is_file(), f"missing app/main.py at {stage}")
                        expected_cmd = new_cmd if win_cmd in exchanges else old_cmd
                        self.assertEqual(win_cmd.read_bytes(), expected_cmd, stage)
                        self.assertEqual(live_receipt.is_file(), not receipt_gap, stage)
                        version = win_verify([str(win_cmd), "--version"]).strip()
                        self.assertEqual(version, new_version if main_cutover else old_version, stage)
                        if receipt_gap:
                            gap_versions.append(version)
                        probes += 1

                    def win_exchange(source, target):
                        nonlocal main_cutover
                        self.assertTrue(in_switch)
                        assert_win_available(f"before_exchange:{target.name}")
                        manage_install._darwin_renamex_np(source, target, manage_install.RENAME_SWAP)
                        exchanges.append(target)
                        if target == win_main:
                            main_cutover = True
                        assert_win_available(f"after_exchange:{target.name}")

                    def win_rename(source, target):
                        nonlocal in_switch, main_cutover, receipt_gap
                        if in_switch:
                            assert_win_available(f"before_rename:{target.name}")
                            self.assertNotIn(source, (win_main, win_cmd))
                        orig_rename(source, target)
                        if target == win_tx:
                            in_switch = True
                        elif in_switch:
                            if source.parent == win_main.parent / "releases" and target.is_relative_to(win_tx):
                                main_cutover = True
                            if source == live_receipt:
                                receipt_gap = True
                            elif target == live_receipt:
                                receipt_gap = False
                            assert_win_available(f"after_rename:{target.name}")

                    with (
                        patch.object(manage_install, "__file__", str(source_root / "scripts/manage_install.py")),
                        patch.object(manage_install, "_supports_rename_swap", return_value=False),
                        patch.object(manage_install, "_exchange_data", side_effect=win_exchange),
                        patch.object(manage_install, "rename_exclusive", side_effect=win_rename),
                        redirect_stdout(io.StringIO()),
                    ):
                        manage_install.update(win_prefix)
                    self.assertEqual(exchanges, expected_exchanges)
                    self.assertEqual(gap_versions, [new_version, new_version])
                    self.assertFalse(receipt_gap)
                    self.assertEqual(probes, 10 + 4 * len(expected_exchanges))

                with patch.object(sys, "executable", str(alt_python_2)):
                    check_win_update(ROOT, "今日运势 1.6.0", expected_v1, [win_cmd, win_main])
                    check_win_update(source_162, expected_v1, NEXT, [])
                with redirect_stdout(io.StringIO()):
                    manage_install.uninstall(win_prefix)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_in_flight_cli_keeps_single_generation_across_update_and_rollback(self):
        source_v2 = self._copy_source_tree(self.root / "in-flight-source-v2")
        (source_v2 / "daily_fortune/__init__.py").write_text(
            (ROOT / "daily_fortune/__init__.py").read_text(encoding="utf-8").replace(__version__, NEXT_VERSION),
            encoding="utf-8",
        )
        (source_v2 / "daily_fortune/content.py").write_text(
            (ROOT / "daily_fortune/content.py").read_text(encoding="utf-8") + "\n# V162 marker\n",
            encoding="utf-8",
        )
        (source_v2 / "daily_fortune/render.py").write_text(
            (ROOT / "daily_fortune/render.py").read_text(encoding="utf-8").replace(
                "穷观阵启 · 本座推演今日卦势",
                "穷观阵二期 · 一点六点二推演卦势",
            ),
            encoding="utf-8",
        )
        v2_manager = source_v2 / "scripts/manage_install.py"

        trace_shim = self.root / "trace-python-shim"
        trace_shim.write_text(
            f"""#!{sys.executable} -I
import json
import linecache
import os
import runpy
import sys
import time
from pathlib import Path

mode = os.environ.get("DF_TRACE_MODE")
if not mode:
    os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])

args = list(sys.argv[1:])
script_index = None
for idx, arg in enumerate(args):
    if not arg.startswith("-"):
        script_index = idx
        break
assert script_index is not None, f"missing script path in {{args!r}}"
script_path = args[script_index]
sys.argv = [script_path, *args[script_index + 1 :]]

paused_file = Path(os.environ["DF_PAUSED_FILE"])
resume_file = Path(os.environ["DF_RESUME_FILE"])
triggered = False

def tracer(frame, event, arg):
    global triggered
    if triggered or event != "line":
        return tracer
    filename = frame.f_code.co_filename
    if mode == "after_engine_before_render":
        if (
            filename.endswith("cli.py")
            and "daily_fortune.engine" in sys.modules
            and "daily_fortune.render" not in sys.modules
            and "from .followup import" in linecache.getline(filename, frame.f_lineno)
        ):
            triggered = True
    elif mode == "before_trampoline_dispatch":
        if (
            Path(filename).name == "main.py"
            and frame.f_code.co_name == "_dispatch"
            and "daily_fortune" not in sys.modules
            and "runpy.run_path" in linecache.getline(filename, frame.f_lineno)
        ):
            triggered = True
    if triggered:
        pkg = sys.modules.get("daily_fortune")
        payload = {{
            "version": getattr(pkg, "__version__", None),
            "engine_loaded": "daily_fortune.engine" in sys.modules,
            "render_loaded": "daily_fortune.render" in sys.modules,
            "daily_fortune_loaded": "daily_fortune" in sys.modules,
        }}
        paused_file.write_text(json.dumps(payload), encoding="utf-8")
        while not resume_file.exists():
            time.sleep(0.01)
        sys.settrace(None)
        return None
    return tracer

sys.settrace(tracer)
runpy.run_path(script_path, run_name="__main__")
""",
            encoding="utf-8",
        )
        trace_shim.chmod(0o755)
        shim_env = dict(self.env, PYTHON=str(trace_shim))

        def wait_for_pause(flag: Path) -> dict[str, object]:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if flag.is_file():
                    raw = flag.read_text(encoding="utf-8")
                    if raw:
                        return json.loads(raw)
                time.sleep(0.01)
            raise AssertionError(f"timed out waiting for pause flag {flag}")

        golden_v1_ver = CURRENT + "\n"

        # 1a. Forward current -> next paused mid-import after engine, before render.
        self.prefix = self.root / "in-flight-forward-snapshot"
        self.manage("install", env=shim_env)
        expected_1a_v1 = subprocess.check_output(
            [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
            env=shim_env, text=True,
        )
        paused_1a = self.root / "paused-1a.json"
        resume_1a = self.root / "resume-1a"
        proc_1a = subprocess.Popen(
            [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
            env=dict(shim_env, DF_TRACE_MODE="after_engine_before_render", DF_PAUSED_FILE=str(paused_1a), DF_RESUME_FILE=str(resume_1a)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            state_1a = wait_for_pause(paused_1a)
            self.assertEqual(state_1a["version"], __version__)
            self.assertTrue(state_1a["engine_loaded"])
            self.assertFalse(state_1a["render_loaded"])
            self.manage("update", manager=v2_manager, env=shim_env)
            expected_1a_v2 = subprocess.check_output(
                [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
                env=shim_env, text=True,
            )
            self.assertNotEqual(expected_1a_v1, expected_1a_v2)
            resume_1a.write_text("go", encoding="utf-8")
            out_1a, err_1a = proc_1a.communicate(timeout=15)
            self.assertEqual(proc_1a.returncode, 0, err_1a)
            self.assertEqual(err_1a, "")
            self.assertEqual(out_1a, expected_1a_v1)
        finally:
            if not resume_1a.exists():
                resume_1a.write_text("go", encoding="utf-8")
            if proc_1a.poll() is None:
                proc_1a.kill()
            proc_1a.communicate()
        self.manage("uninstall", env=shim_env)

        # 1b. Forward current -> next paused inside app/main.py trampoline before dispatch.
        self.prefix = self.root / "in-flight-forward-trampoline"
        self.manage("install", env=shim_env)
        expected_1b_v1 = subprocess.check_output(
            [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
            env=shim_env, text=True,
        )
        paused_1b = self.root / "paused-1b.json"
        resume_1b = self.root / "resume-1b"
        proc_1b = subprocess.Popen(
            [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
            env=dict(shim_env, DF_TRACE_MODE="before_trampoline_dispatch", DF_PAUSED_FILE=str(paused_1b), DF_RESUME_FILE=str(resume_1b)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            state_1b = wait_for_pause(paused_1b)
            self.assertFalse(state_1b["daily_fortune_loaded"])
            self.manage("update", manager=v2_manager, env=shim_env)
            expected_1b_v2 = subprocess.check_output(
                [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
                env=shim_env, text=True,
            )
            self.assertNotEqual(expected_1b_v1, expected_1b_v2)
            resume_1b.write_text("go", encoding="utf-8")
            out_1b, err_1b = proc_1b.communicate(timeout=15)
            self.assertEqual(proc_1b.returncode, 0, err_1b)
            self.assertEqual(err_1b, "")
            self.assertEqual(out_1b, expected_1b_v2)
        finally:
            if not resume_1b.exists():
                resume_1b.write_text("go", encoding="utf-8")
            if proc_1b.poll() is None:
                proc_1b.kill()
            proc_1b.communicate()
        self.manage("uninstall", env=shim_env)

        # 2. Rollback 1.5.0 -> current (EIO archiving backup): both --version and --full survive rollback.
        self.prefix = self.root / "in-flight-rollback"
        self.install_previous_release()
        self.run_installed("--plain")
        state_rb = {path.name: path.read_bytes() for path in (self.base / "state").iterdir()}
        paused_rb_ver = self.root / "paused-rb-ver.json"
        paused_rb_full = self.root / "paused-rb-full.json"
        resume_rb = self.root / "resume-rb"
        rb_procs: list[subprocess.Popen[str]] = []

        orig_retire = manage_install.retire_change
        failed_once = False

        def pause_and_fail_backup(prefix, pending, *args, **kwargs):
            nonlocal failed_once
            if not failed_once and kwargs.get("keep_backup"):
                failed_once = True
                for p_file, cmd_args in (
                    (paused_rb_ver, ["--version"]),
                    (paused_rb_full, ["--full", "--date", "2026-11-08", "--plain"]),
                ):
                    proc = subprocess.Popen(
                        [str(self.launcher), *cmd_args],
                        env=dict(
                            shim_env,
                            DF_TRACE_MODE="after_engine_before_render",
                            DF_PAUSED_FILE=str(p_file),
                            DF_RESUME_FILE=str(resume_rb),
                        ),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    rb_procs.append(proc)
                    st = wait_for_pause(p_file)
                    self.assertEqual(st["version"], __version__)
                    self.assertFalse(st["render_loaded"])
                raise OSError(errno.EIO, "isolated one-time backup failure")
            return orig_retire(prefix, pending, *args, **kwargs)

        try:
            with patch.dict(os.environ, {"PYTHON": str(trace_shim)}), \
                    patch.object(manage_install, "retire_change", side_effect=pause_and_fail_backup):
                with self.assertRaisesRegex(manage_install.InstallError, "已恢复原版本"):
                    manage_install.update(manage_install.prefix_path(self.prefix))
            self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
            self.assertFalse((self.base / "app/releases").exists())
            resume_rb.write_text("go", encoding="utf-8")
            out_ver, err_ver = rb_procs[0].communicate(timeout=15)
            out_full, err_full = rb_procs[1].communicate(timeout=15)
            self.assertEqual(rb_procs[0].returncode, 0, err_ver)
            self.assertEqual(err_ver, "")
            self.assertEqual(out_ver, golden_v1_ver)
            self.assertEqual(rb_procs[1].returncode, 0, err_full)
            self.assertEqual(err_full, "")
        finally:
            if not resume_rb.exists():
                resume_rb.write_text("go", encoding="utf-8")
            for proc in rb_procs:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
        self.assertEqual({path.name: path.read_bytes() for path in (self.base / "state").iterdir()}, state_rb)
        self.manage("update", env=shim_env)
        self.assertEqual(self.run_installed("--version"), golden_v1_ver)
        expected_rb_v1_full = subprocess.check_output(
            [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
            env=shim_env, text=True,
        )
        self.assertEqual(out_full, expected_rb_v1_full)
        self.manage("uninstall", env=shim_env)

        # 3. A 1.5.0 process can still import its original render modules during
        # migration and after a further versioned update has completed.
        self.prefix = self.root / "in-flight-150-after-update"
        self.install_previous_release()
        old_render = self.base / "app/daily_fortune/render.py"
        old_render_stat = old_render.stat()
        hist_env = dict(shim_env, DAILY_FORTUNE_HOME=str(self.base / "state"))
        golden_150_full = subprocess.check_output(
            [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
            env=hist_env, text=True,
        )
        paused_hist_a = self.root / "paused-hist-a.json"
        resume_hist_a = self.root / "resume-hist-a"
        proc_hist_a = subprocess.Popen(
            [str(trace_shim), "-I", "-B", str(self.base / "app/main.py"), "--full", "--date", "2026-11-08", "--plain"],
            env=dict(hist_env, DF_TRACE_MODE="after_engine_before_render", DF_PAUSED_FILE=str(paused_hist_a), DF_RESUME_FILE=str(resume_hist_a)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            st_a = wait_for_pause(paused_hist_a)
            self.assertEqual(st_a["version"], "1.5.0")
            self.assertTrue(st_a["engine_loaded"])
            self.assertFalse(st_a["render_loaded"])
            self.manage("update", env=shim_env)
            self.assertEqual(self.run_installed("--version"), golden_v1_ver)
            self.manage("update", manager=v2_manager, env=shim_env)
            self.assertEqual(self.run_installed("--version").strip(), NEXT)
            self.assertTrue(os.path.samestat(old_render_stat, old_render.stat()))
            resume_hist_a.write_text("go", encoding="utf-8")
            out_a, err_a = proc_hist_a.communicate(timeout=15)
            self.assertEqual(proc_hist_a.returncode, 0, err_a)
            self.assertEqual(out_a, golden_150_full)
            self.assertEqual(err_a, "")
            self.assertNotEqual(golden_150_full, expected_rb_v1_full)
        finally:
            if not resume_hist_a.exists():
                resume_hist_a.write_text("go", encoding="utf-8")
            if proc_hist_a.poll() is None:
                proc_hist_a.kill()
            proc_hist_a.communicate()
        self.manage("uninstall", env=shim_env)
        self.assertFalse(old_render.exists())

        self.prefix = self.root / "in-flight-150-before-step4"
        self.install_previous_release()
        hist_env_b = dict(shim_env, DAILY_FORTUNE_HOME=str(self.base / "state"))
        golden_150_full_b = subprocess.check_output(
            [str(self.launcher), "--full", "--date", "2026-11-08", "--plain"],
            env=hist_env_b, text=True,
        )
        paused_hist_b = self.root / "paused-hist-b.json"
        resume_hist_b = self.root / "resume-hist-b"
        proc_hist_b = subprocess.Popen(
            [str(trace_shim), "-I", "-B", str(self.base / "app/main.py"), "--full", "--date", "2026-11-08", "--plain"],
            env=dict(hist_env_b, DF_TRACE_MODE="after_engine_before_render", DF_PAUSED_FILE=str(paused_hist_b), DF_RESUME_FILE=str(resume_hist_b)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        orig_rename = manage_install.rename_exclusive
        resolved_b = manage_install.prefix_path(self.prefix)
        legacy_pkg = resolved_b / manage_install.APP / "daily_fortune"
        pending = resolved_b / manage_install.BASE / manage_install.TRANSACTION

        def flush_hist_before_step4(source, target):
            self.assertNotEqual(Path(source), legacy_pkg)
            if Path(target) == pending / "app/daily_fortune":
                self.assertEqual(Path(source), pending / "new/app/daily_fortune")
                self.assertTrue(legacy_pkg.is_dir())
                resume_hist_b.write_text("go", encoding="utf-8")
                out_b, err_b = proc_hist_b.communicate(timeout=15)
                self.assertEqual(proc_hist_b.returncode, 0, err_b)
                self.assertEqual(out_b, golden_150_full_b)
            orig_rename(source, target)

        try:
            st_b = wait_for_pause(paused_hist_b)
            self.assertEqual(st_b["version"], "1.5.0")
            with patch.dict(os.environ, {"PYTHON": str(trace_shim)}), \
                    patch.object(manage_install, "rename_exclusive", side_effect=flush_hist_before_step4), \
                    redirect_stdout(io.StringIO()):
                manage_install.update(resolved_b)
            self.assertTrue(resume_hist_b.exists())
        finally:
            if not resume_hist_b.exists():
                resume_hist_b.write_text("go", encoding="utf-8")
            if proc_hist_b.poll() is None:
                proc_hist_b.kill()
            proc_hist_b.communicate()
        self.manage("uninstall", env=shim_env)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_concurrent_save_during_update_never_lost_swap_and_fallback(self):
        # 1. External edits saved after transaction starts must survive update abort under swap and ENOTSUP.
        for mode in ("swap", "enotsup"):
            with self.subTest(mode=mode):
                self.prefix = self.root / f"concurrent-save-{mode}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                main_path = self.base / "app/main.py"
                main_path.chmod(0o600)
                self.launcher.chmod(0o700)
                main_note = b"\n# external main save\n"
                launcher_note = b"\n# external launcher save\n"
                driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
tx_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
main_file = prefix / manage_install.APP / "main.py"
launcher_file = prefix / manage_install.LAUNCHER
orig_rename = manage_install.rename_exclusive

if {mode == "enotsup"!r}:
    def unsupported_swap(source, target):
        raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))
    manage_install._exchange_data = manage_install.rename_swap
    manage_install.rename_swap = unsupported_swap

def append_and_sync(path: Path, suffix: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        os.write(fd, suffix)
        os.fsync(fd)
    finally:
        os.close(fd)

def wrapped_rename(source, target):
    orig_rename(source, target)
    if Path(target) == tx_dir:
        append_and_sync(main_file, {main_note!r})
        append_and_sync(launcher_file, {launcher_note!r})

manage_install.rename_exclusive = wrapped_rename
raise SystemExit(manage_install.main())
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("外部修改", res.stderr)
                self.assertTrue(main_path.read_bytes().endswith(main_note))
                self.assertTrue(self.launcher.read_bytes().endswith(launcher_note))
                self.assertEqual(main_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.launcher.stat().st_mode & 0o777, 0o700)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertFalse((self.base / "app/releases").exists())
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 2. An in-place write immediately before fallback exchange is caught and restored.
        self.prefix = self.root / "concurrent-inplace-enotsup"
        self.install_previous_release()
        main_path = self.base / "app/main.py"
        inplace_note = b"\n# late inplace edit\n"
        inplace_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_swap = manage_install.rename_swap
edited = False

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def wrapped_exchange(source, target):
    global edited
    if Path(target) == main_file and not edited:
        edited = True
        fd = os.open(main_file, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, {inplace_note!r})
            os.fsync(fd)
        finally:
            os.close(fd)
    orig_swap(source, target)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = wrapped_exchange
raise SystemExit(manage_install.main())
"""
        inplace_res = subprocess.run(
            [sys.executable, "-B", "-c", inplace_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(inplace_res.returncode, 1, inplace_res.stdout + inplace_res.stderr)
        self.assertIn("外部修改", inplace_res.stderr)
        self.assertTrue(main_path.read_bytes().endswith(inplace_note))
        self.assertFalse((self.base / manage_install.TRANSACTION).exists())
        self.assertFalse((self.base / "app/releases").exists())

        # 3. Crash right after rename_swap(staged_main, live_main) on an externally edited file recovers on retry.
        self.prefix = self.root / "concurrent-mid-swap-crash"
        self.install_previous_release()
        main_path = self.base / "app/main.py"
        crash_note = b"\n# mid swap concurrent note\n"
        mid_crash_driver = f"""
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
tx_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
main_file = prefix / manage_install.APP / "main.py"
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap

def wrapped_rename(source, target):
    orig_rename(source, target)
    if Path(target) == tx_dir:
        fd = os.open(main_file, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, {crash_note!r})
            os.fsync(fd)
        finally:
            os.close(fd)

def crash_on_main_swap(source, target):
    orig_swap(source, target)
    if Path(target) == main_file:
        os._exit(73)

manage_install.rename_exclusive = wrapped_rename
manage_install.rename_swap = crash_on_main_swap
raise SystemExit(manage_install.main())
"""
        mid_crashed = subprocess.run(
            [sys.executable, "-B", "-c", mid_crash_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(mid_crashed.returncode, 73, mid_crashed.stdout + mid_crashed.stderr)
        retried = self.manage("update", success=False)
        self.assertIn("外部修改", retried.stderr)
        self.assertTrue(main_path.read_bytes().endswith(crash_note))
        self.assertFalse((self.base / manage_install.TRANSACTION).exists())
        self.assertFalse((self.base / "app/releases").exists())

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_legacy_python39_migration_cutover_and_rollback_order(self):
        legacy_py39 = self.root / "python39-strict-shim"
        legacy_py39.write_text(
            f"""#!{sys.executable}
import os
import sys

args = sys.argv[1:]
script_idx = next(i for i, a in enumerate(args) if not a.startswith("-"))
script_path = args[script_idx]
with open(script_path, "rb") as stream:
    raw = stream.read()
if b"VERSIONED_DISPATCHER =" in raw or b"RELEASE_ID =" in raw:
    sys.stderr.write("今日运势需要 Python 3.11 或更新版本。\\n")
    raise SystemExit(1)
os.execv({sys.executable!r}, [{sys.executable!r}, *args])
""",
            encoding="utf-8",
        )
        legacy_py39.chmod(0o755)
        old_env = dict(self.env, PYTHON=str(legacy_py39))

        for mode in ("swap", "enotsup"):
            with self.subTest(mode=mode):
                self.prefix = self.root / f"py39-forward-{mode}"
                old_release = self.root / f"old-rel-{mode}"
                with ZipFile(MACOS_FIXTURE) as archive:
                    archive.extractall(old_release)
                self.manage("install", env=old_env, manager=old_release / "scripts/manage_install.py")
                probe_driver = f"""
import errno
import subprocess
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
launcher = prefix / manage_install.LAUNCHER
app_main = prefix / manage_install.APP / "main.py"
tx_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
in_switch = False
probes = 0
exchanged = []

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def check_cli(stage: str) -> None:
    global probes
    proc = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"incompatible runtime at {{stage}}: {{proc.stderr}}"
    expected = {CURRENT!r} if app_main in exchanged else "今日运势 1.5.0"
    assert proc.stdout.strip() == expected, f"wrong version at {{stage}}: {{proc.stdout}}"
    probes += 1

def wrapped_swap(source, target):
    if in_switch:
        check_cli(f"before_swap:{{target.name}}")
    orig_swap(source, target)
    if in_switch:
        if target in (launcher, app_main):
            exchanged.append(target)
        check_cli(f"after_swap:{{target.name}}")

def wrapped_rename(source, target):
    global in_switch
    if in_switch:
        check_cli(f"before_rename:{{target.name}}")
        assert source not in (launcher, app_main), source
    orig_rename(source, target)
    if target == tx_dir:
        in_switch = True
    elif in_switch:
        check_cli(f"after_rename:{{target.name}}")

if {mode == "enotsup"!r}:
    manage_install.rename_swap = unsupported_swap
    manage_install._exchange_data = wrapped_swap
else:
    manage_install.rename_swap = wrapped_swap
manage_install.rename_exclusive = wrapped_rename
rc = manage_install.main()
assert exchanged == [launcher, app_main], exchanged
print(f"PROBES={{probes}}")
raise SystemExit(rc)
"""
                fwd = subprocess.run(
                    [sys.executable, "-B", "-c", probe_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=60,
                )
                self.assertEqual(fwd.returncode, 0, fwd.stdout + fwd.stderr)
                self.assertRegex(fwd.stdout, r"PROBES=18\b")
                self.assertIn(CURRENT, self.run_installed("--version"))
                self.manage("uninstall")

        # Rollback after both LAUNCHER and app/main.py switched also keeps every boundary runnable.
        for mode in ("swap", "enotsup"):
            with self.subTest(rollback_mode=mode):
                self.prefix = self.root / f"py39-rollback-{mode}"
                old_release = self.root / f"old-rel-rb-{mode}"
                with ZipFile(MACOS_FIXTURE) as archive:
                    archive.extractall(old_release)
                self.manage("install", env=old_env, manager=old_release / "scripts/manage_install.py")
                crash_after_main = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def w_swap(source, target):
    orig_swap(source, target)
    if Path(target) == main_file:
        os._exit(73)

def w_rename(source, target):
    orig_rename(source, target)
    if Path(target) == main_file:
        os._exit(73)

if {mode == "enotsup"!r}:
    manage_install.rename_swap = unsupported_swap
    manage_install._exchange_data = w_swap
else:
    manage_install.rename_swap = w_swap
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", crash_after_main, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                rb_probe = """
import errno
import subprocess
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
launcher = prefix / manage_install.LAUNCHER
orig_exec = manage_install._execute_recovery_ops
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
in_rec = False
order = []

def check_cli(stage):
    proc = subprocess.run([str(launcher), "--version"], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"incompatible runtime during rollback at {stage}: {proc.stderr}"

def wrapped_exec(ops, **kwargs):
    global in_rec
    in_rec = True
    try:
        return orig_exec(ops, **kwargs)
    finally:
        in_rec = False

def w_swap(s, t):
    if in_rec:
        check_cli(f"before_swap:{Path(t).name}")
        order.append(("swap", Path(t).name))
    orig_swap(s, t)
    if in_rec:
        check_cli(f"after_swap:{Path(t).name}")

def w_rename(s, t):
    if in_rec:
        check_cli(f"before_rename:{Path(t).name}")
        order.append(("rename", Path(t).name))
    orig_rename(s, t)
    if in_rec:
        check_cli(f"after_rename:{Path(t).name}")

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

manage_install._execute_recovery_ops = wrapped_exec
if sys.argv.pop(1) == "enotsup":
    manage_install.rename_swap = unsupported_swap
    manage_install._exchange_data = w_swap
else:
    manage_install.rename_swap = w_swap
manage_install.rename_exclusive = w_rename
rc = manage_install.main()
targets = [name for _, name in order]
assert targets.index("main.py") < targets.index(launcher.name), targets
print("ROLLBACK_ORDER_OK")
raise SystemExit(rc)
"""
                resumed = subprocess.run(
                    [sys.executable, "-B", "-c", rb_probe, mode, "install", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(resumed.returncode, 1, resumed.stdout + resumed.stderr)
                self.assertIn("已恢复上次未完成", resumed.stdout)
                self.assertIn("ROLLBACK_ORDER_OK", resumed.stdout, resumed.stdout + resumed.stderr)
                self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
                self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名与扩展属性")
    def test_rollback_preserves_permissions_and_xattrs(self):
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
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
        attr_name = b"user.df_audit_test"

        def put_xattr(path: Path, value: bytes) -> None:
            rc = setxattr(os.fsencode(path), attr_name, value, len(value), 0, 1)
            if rc != 0:
                self.skipTest("当前临时目录文件系统不支持扩展属性。")

        def read_xattr(path: Path) -> bytes:
            size = getxattr(os.fsencode(path), attr_name, None, 0, 0, 1)
            if size < 0:
                return b""
            buf = ctypes.create_string_buffer(size)
            got = getxattr(os.fsencode(path), attr_name, buf, size, 0, 1)
            return buf.raw[:got] if got > 0 else b""

        cases = (
            ("untouched_before_switch", False, False, "tx"),
            ("post_switch_swap", False, False, "receipt"),
            ("post_switch_enotsup", True, False, "receipt"),
            ("post_switch_enotsup_exdev", True, True, "receipt"),
        )
        for name, use_enotsup, simulate_exdev, stop_target in cases:
            with self.subTest(case=name):
                self.prefix = self.root / f"perm-xattr-{name}"
                self.install_previous_release()
                app_main = self.base / "app/main.py"
                app_main.chmod(0o600)
                self.launcher.chmod(0o700)
                put_xattr(app_main, b"owner-main-attr")
                put_xattr(self.launcher, b"owner-launcher-attr")
                if read_xattr(app_main) != b"owner-main-attr":
                    self.skipTest("无法在临时目录读回扩展属性。")
                orig_main_ino = app_main.lstat().st_ino
                orig_launcher_ino = self.launcher.lstat().st_ino

                stop_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
tx_dir = prefix / manage_install.BASE / manage_install.TRANSACTION
receipt_file = prefix / manage_install.RECEIPT
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
orig_link = os.link

if {use_enotsup!r}:
    def unsupported_swap(source, target):
        raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))
    manage_install._exchange_data = orig_swap
    manage_install.rename_swap = unsupported_swap
    orig_swap = unsupported_swap

def crosses(s, t):
    src = Path(s).resolve()
    dst = Path(t).resolve()
    return (src.is_relative_to(bin_dir) and dst.is_relative_to(share_dir)) or (src.is_relative_to(share_dir) and dst.is_relative_to(bin_dir))

if {simulate_exdev!r}:
    def xv_link(s, t):
        if crosses(s, t):
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(s), None, str(t))
        return orig_link(s, t)
    os.link = xv_link

def w_rename(s, t):
    if {simulate_exdev!r} and crosses(s, t):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(s), None, str(t))
    if {stop_target == "receipt"!r} and Path(s) == receipt_file:
        os._exit(73)
    orig_rename(s, t)
    if {stop_target == "tx"!r} and Path(t) == tx_dir:
        os._exit(73)

def w_swap(s, t):
    if {stop_target == "receipt"!r} and Path(t) == receipt_file:
        os._exit(73)
    orig_swap(s, t)

manage_install.rename_exclusive = w_rename
manage_install.rename_swap = w_swap
raise SystemExit(manage_install.main())
"""
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", stop_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                if simulate_exdev:
                    recovered = subprocess.run(
                        [sys.executable, "-B", "-c", stop_driver, "install", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                else:
                    recovered = self.manage("install", success=False)
                self.assertEqual(recovered.returncode, 1, recovered.stdout + recovered.stderr)
                self.assertIn("已恢复上次未完成", recovered.stdout)
                self.assertEqual(app_main.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.launcher.stat().st_mode & 0o777, 0o700)
                self.assertEqual(read_xattr(app_main), b"owner-main-attr")
                self.assertEqual(read_xattr(self.launcher), b"owner-launcher-attr")
                if stop_target == "tx":
                    self.assertEqual(app_main.lstat().st_ino, orig_main_ino)
                    self.assertEqual(self.launcher.lstat().st_ino, orig_launcher_ino)
                self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
                self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_versioned_recovery_quarantines_outer_app_and_releases_notes(self):
        alt_python = self.root / "alt-python-outer"
        alt_python.symlink_to(sys.executable)
        source_add = self._copy_source_tree(self.root / "source-outer-add")
        (source_add / "daily_fortune/optional_detail.py").write_text("EXTRA = 1\n", encoding="utf-8")

        for kind in ("same_rid_launcher", "different_rid_module"):
            for followup in ("update", "install", "uninstall"):
                with self.subTest(kind=kind, followup=followup):
                    self.prefix = self.root / f"outer-note-{kind}-{followup}"
                    self.manage("install", env=dict(self.env, PYTHON=str(alt_python)))
                    self.run_installed("--plain")
                    src_dir = ROOT if kind == "same_rid_launcher" else source_add
                    mgr = src_dir / "scripts/manage_install.py"
                    crash_driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
launcher_file = prefix / manage_install.LAUNCHER
orig_swap = manage_install.rename_swap

def on_swap(s, t):
    orig_swap(s, t)
    if Path(t) == launcher_file:
        os._exit(73)

manage_install.rename_swap = on_swap
raise SystemExit(manage_install.main())
"""
                    crashed = subprocess.run(
                        [sys.executable, "-B", "-c", crash_driver, "update", "--prefix", str(self.prefix)],
                        cwd=src_dir, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    app_note = self.base / "app/operator-note.txt"
                    rel_note = self.base / "app/releases/operator-note.txt"
                    app_note.write_text("outer app note", encoding="utf-8")
                    rel_note.write_text("outer releases note", encoding="utf-8")

                    resumed = self.manage(
                        followup,
                        success=(followup != "install"),
                        manager=mgr if followup == "update" else MANAGER,
                    )
                    self.assertIn("已恢复上次未完成", resumed.stdout)
                    self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                    self.assertFalse(app_note.exists())
                    self.assertFalse(rel_note.exists())
                    (preserved,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                    self.assertEqual(
                        (preserved / ".preserved-from-live-app/operator-note.txt").read_text(encoding="utf-8"),
                        "outer app note",
                    )
                    self.assertEqual(
                        (preserved / ".preserved-from-live-app/releases/operator-note.txt").read_text(encoding="utf-8"),
                        "outer releases note",
                    )
                    if followup != "uninstall":
                        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_legacy_damaged_evacuate_and_duplicate_old_states_recover(self):
        old_release = self.root / "legacy-damaged-old"
        with ZipFile(MACOS_FIXTURE) as archive:
            archive.extractall(old_release)

        def setup_legacy_pair(name: str):
            self.prefix = self.root / name
            self.manage("install", manager=old_release / "scripts/manage_install.py")
            self.run_installed("--plain")
            receipt_path = self.base / "receipt.json"
            old_files = manage_install.read_receipt(receipt_path)
            new_files = dict(old_files)
            extra_rel = f"{manage_install.APP.as_posix()}/daily_fortune/optional_detail.py"
            extra_bytes = b"EXTRA = 1\n"
            new_files[extra_rel] = manage_install.digest(extra_bytes)
            pending = self.base / manage_install.TRANSACTION
            (pending / "new").mkdir(parents=True)
            (pending / "bin").mkdir(parents=True)
            return old_files, new_files, extra_bytes, pending

        for kind in ("left_evac", "left_half"):
            for followup in ("update", "install", "uninstall"):
                with self.subTest(kind=kind, followup=followup):
                    old_files, new_files, extra_bytes, pending = setup_legacy_pair(f"damaged-{kind}-{followup}")
                    if kind == "left_evac":
                        shutil.copytree(self.base / "app", pending / "new/app")
                        evac_dir = pending / f".evacuate-{manage_install.uuid.uuid4().hex}-app"
                        (self.base / "app").rename(evac_dir)
                        (evac_dir / "daily_fortune/optional_detail.py").write_bytes(extra_bytes)
                        (pending / "new/bin").mkdir(parents=True)
                        shutil.copy2(self.launcher, pending / "new/bin" / self.launcher.name)
                        (pending / "new/receipt.json").write_bytes(manage_install.receipt_bytes(new_files))
                    else:
                        shutil.copytree(self.base / "app", pending / "app")
                        preserved_mod = pending / ".preserved-from-app/daily_fortune/optional_detail.py"
                        preserved_mod.parent.mkdir(parents=True)
                        preserved_mod.write_bytes(extra_bytes)
                        (pending / "new/receipt.json").write_bytes(manage_install.receipt_bytes(new_files))
                    journal = manage_install._Journal(old_files=old_files, new_files=new_files)
                    (pending / manage_install.JOURNAL).write_text(
                        json.dumps(journal.to_dict(), ensure_ascii=False),
                        encoding="utf-8",
                    )

                    resumed = self.manage(followup, success=(followup != "install"))
                    self.assertIn("已恢复上次未完成", resumed.stdout)
                    self.assertFalse(pending.exists())
                    if kind == "left_half":
                        (preserved,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                        self.assertEqual(
                            (preserved / ".preserved-from-app/daily_fortune/optional_detail.py").read_bytes(),
                            extra_bytes,
                        )
                    if followup == "update":
                        self.assertIn("更新完成", resumed.stdout)
                        self.manage("uninstall")
                    elif followup == "uninstall":
                        self.assertIn("卸载完成", resumed.stdout)
                        self.assertFalse((self.base / "app").exists())
                    else:
                        self.assertEqual(
                            manage_install.check_installation(manage_install.prefix_path(self.prefix)),
                            old_files,
                        )
                        self.manage("uninstall")

        # Ambiguous multiple .evacuate-*-app matching old_files must refuse cleanly rather than guessing.
        old_files, new_files, _, pending = setup_legacy_pair("damaged-left-evac-ambiguous")
        evac_1 = pending / f".evacuate-{manage_install.uuid.uuid4().hex}-app"
        evac_2 = pending / f".evacuate-{manage_install.uuid.uuid4().hex}-app"
        shutil.copytree(self.base / "app", evac_1)
        (self.base / "app").rename(evac_2)
        journal = manage_install._Journal(old_files=old_files, new_files=new_files)
        (pending / manage_install.JOURNAL).write_text(json.dumps(journal.to_dict(), ensure_ascii=False), encoding="utf-8")
        refused = self.manage("update", success=False)
        self.assertTrue(evac_1.exists() and evac_2.exists())
        self.assertTrue(pending.exists())
        self.assertIn("未知文件", refused.stderr)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_recovery_verifies_full_source_parent_chain_before_quarantine(self):
        alt_python = self.root / "alt-python-parent-trace"
        alt_python.symlink_to(sys.executable)
        self.prefix = self.root / "trusted-parent-order"
        self.manage("install", env=dict(self.env, PYTHON=str(alt_python)))
        (rid_dir,) = (self.base / "app/releases").iterdir()
        note_path = rid_dir / "daily_fortune/ordinary-note.txt"

        crash_driver = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
launcher_file = prefix / manage_install.LAUNCHER
orig_swap = manage_install.rename_swap

def on_swap(s, t):
    orig_swap(s, t)
    if Path(t) == launcher_file:
        os._exit(73)

manage_install.rename_swap = on_swap
raise SystemExit(manage_install.main())
"""
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", crash_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        note_path.write_text("parent check trace note", encoding="utf-8")

        trace_driver = """
import json
import sys
from scripts import manage_install

events = []
orig_check = manage_install.safe_parent_chain
orig_rename = manage_install.rename_exclusive

def traced_check(root, path):
    events.append(["check", str(root), str(path)])
    return orig_check(root, path)

def traced_rename(src, dst):
    events.append(["move", str(src), str(dst)])
    return orig_rename(src, dst)

manage_install.safe_parent_chain = traced_check
manage_install.rename_exclusive = traced_rename
rc = manage_install.main()
print("TRACE=" + json.dumps(events))
raise SystemExit(rc)
"""
        traced = subprocess.run(
            [sys.executable, "-B", "-c", trace_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(traced.returncode, 0, traced.stdout + traced.stderr)
        trace_line = next(line for line in traced.stdout.splitlines() if line.startswith("TRACE="))
        events = json.loads(trace_line.removeprefix("TRACE="))
        resolved_prefix = str(manage_install.prefix_path(self.prefix))
        resolved_pkg = str(manage_install.prefix_path(note_path.parent))
        resolved_note = str(manage_install.prefix_path(note_path))
        move_idx = next(i for i, ev in enumerate(events) if ev[0] == "move" and ev[1] == resolved_note)
        pre_checks = [ev for ev in events[:move_idx] if ev[0] == "check" and ev[1] == resolved_prefix]
        self.assertTrue(
            any(Path(ev[2]) == Path(resolved_pkg) for ev in pre_checks),
            f"missing full source parent chain check before quarantine move: {pre_checks!r}",
        )
        self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_cross_volume_bin_and_share_uninstall_and_rollback_no_untracked_files(self):
        cross_volume_driver = """
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
orig_rename = manage_install.rename_exclusive
orig_os_replace = os.replace
orig_os_link = os.link

def crosses(source, target):
    src = Path(source).resolve()
    dst = Path(target).resolve()
    return (
        (src.is_relative_to(bin_dir) and dst.is_relative_to(share_dir))
        or (src.is_relative_to(share_dir) and dst.is_relative_to(bin_dir))
    )

def xv_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    return orig_rename(source, target)

def xv_os_replace(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    return orig_os_replace(source, target)

def xv_os_link(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    return orig_os_link(source, target)

manage_install.rename_exclusive = xv_rename
os.replace = xv_os_replace
os.link = xv_os_link
raise SystemExit(manage_install.main())
"""
        self.prefix = self.root / "cross-volume-uninstall-lifecycle"
        res_inst = subprocess.run(
            [sys.executable, "-B", "-c", cross_volume_driver, "install", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(res_inst.returncode, 0, res_inst.stdout + res_inst.stderr)
        draw_out = self.run_installed("--plain")
        self.assertIn("穷观阵推演已毕", draw_out)
        uid_before = (self.base / "state/user-id").read_bytes()

        res_upd = subprocess.run(
            [sys.executable, "-B", "-c", cross_volume_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(res_upd.returncode, 0, res_upd.stdout + res_upd.stderr)

        # Crash mid-uninstall after moving launcher to registered bin temp, then recover and finish uninstall.
        crash_uninst = """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
orig_rename = manage_install.rename_exclusive

def stop_on_staged_launcher(source, target):
    orig_rename(source, target)
    if Path(target).resolve().parent == bin_dir and Path(target).name.startswith(manage_install.STAGED_LAUNCHER_PREFIX):
        os._exit(73)

manage_install.rename_exclusive = stop_on_staged_launcher
raise SystemExit(manage_install.main())
"""
        crashed_un = subprocess.run(
            [sys.executable, "-B", "-c", crash_uninst, "uninstall", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed_un.returncode, 73, crashed_un.stdout + crashed_un.stderr)
        res_un = subprocess.run(
            [sys.executable, "-B", "-c", cross_volume_driver, "uninstall", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(res_un.returncode, 0, res_un.stdout + res_un.stderr)
        self.assertIn("已恢复上次未完成", res_un.stdout)
        self.assertIn("卸载完成", res_un.stdout)
        self.assertEqual((self.base / "state/user-id").read_bytes(), uid_before)
        self.assertEqual(list((self.prefix / "bin").iterdir()), [])

        # Repro #19: EXDEV rollback when registered staged_launcher holds new launcher + crash during rewrite.
        self.prefix = self.root / "cross-volume-rollback-no-leaked-launcher"
        alt_py = self.root / "alt-py-xv"
        alt_py.symlink_to(sys.executable)
        self.manage("install", env=dict(self.env, PYTHON=str(alt_py)))
        crashed_live = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
receipt_file = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def s_swap(s, t):
    orig_swap(s, t)
    if Path(t) == receipt_file:
        os._exit(73)

manage_install.rename_swap = s_swap
raise SystemExit(manage_install.main())
""",
                "update", "--prefix", str(self.prefix),
            ],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed_live.returncode, 73, crashed_live.stdout + crashed_live.stderr)
        pending = self.base / manage_install.TRANSACTION
        journal = manage_install._parse_journal(pending)
        assert journal.staged_launcher is not None and journal.new_files is not None
        reg_path = self.prefix / journal.staged_launcher
        reg_path.write_bytes(self.launcher.read_bytes())
        self.assertEqual(manage_install.digest(reg_path.read_bytes()), journal.new_files[manage_install.LAUNCHER.as_posix()])

        crash_mid_exdev_rb = """
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
orig_write_meta = manage_install._write_copy_with_metadata

def crosses_volumes(source, target):
    src = Path(source).resolve()
    dst = Path(target).resolve()
    return (src.is_relative_to(share_dir) and dst.is_relative_to(bin_dir)) or (src.is_relative_to(bin_dir) and dst.is_relative_to(share_dir))

def xv_swap(source, target):
    if crosses_volumes(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    return orig_swap(source, target)

def xv_rename(source, target):
    if crosses_volumes(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    return orig_rename(source, target)

def crash_after_write(source, target, raw):
    orig_write_meta(source, target, raw)
    if Path(target).resolve().parent == bin_dir:
        os._exit(76)

manage_install.rename_swap = xv_swap
manage_install.rename_exclusive = xv_rename
manage_install._write_copy_with_metadata = crash_after_write
raise SystemExit(manage_install.main())
"""
        rb_crashed = subprocess.run(
            [sys.executable, "-B", "-c", crash_mid_exdev_rb, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(rb_crashed.returncode, 76, rb_crashed.stdout + rb_crashed.stderr)
        bin_hidden = [p for p in (self.prefix / "bin").iterdir() if p.name != self.launcher.name]
        self.assertEqual(bin_hidden, [reg_path])
        self.manage("update")
        self.manage("uninstall")
        self.assertEqual(list((self.prefix / "bin").iterdir()), [])

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他改名")
    def test_concurrent_atomic_rename_save_and_copyonly_enotsup_never_lose_edits(self):
        # 1. Atomic rename-save immediately before ENOTSUP handoff on main.py and launcher.
        for target_kind in ("main", "launcher"):
            with self.subTest(atomic_before_handoff=target_kind):
                self.prefix = self.root / f"atomic-save-{target_kind}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                main_path = self.base / "app/main.py"
                watch_path = main_path if target_kind == "main" else self.launcher
                note = f"\n# atomic rename save {target_kind}\n".encode("utf-8")
                driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
watch_file = prefix / ({manage_install.APP.as_posix()!r} + "/main.py" if {target_kind == "main"!r} else {manage_install.LAUNCHER.as_posix()!r})
orig_swap = manage_install.rename_swap
fired = False

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def w_exchange(source, target):
    global fired
    if not fired and Path(target) == watch_file:
        fired = True
        tmp = watch_file.with_name(watch_file.name + ".tmp-edit")
        payload = watch_file.read_bytes() + {note!r}
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, watch_file)
    orig_swap(source, target)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_exchange
raise SystemExit(manage_install.main())
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("外部修改", res.stderr)
                self.assertTrue(watch_path.read_bytes().endswith(note))
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 2. A held descriptor and an atomic save edit opposite sides of one exchange.
        self.prefix = self.root / "atomic-save-both"
        self.install_previous_release()
        self.run_installed("--plain")
        state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
        main_path = self.base / "app/main.py"
        old_main = main_path.read_bytes()
        old_note = b"\n# late edit on displaced main\n"
        live_note = b"\n# atomic edit on live main\n"
        dual_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_swap = manage_install.rename_swap

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def w_exchange(source, target):
    if Path(target) != main_file:
        return orig_swap(source, target)
    fd = os.open(main_file, os.O_WRONLY | os.O_APPEND)
    try:
        orig_swap(source, target)
        os.write(fd, {old_note!r})
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp = main_file.with_name(main_file.name + ".tmp-edit")
    tmp.write_bytes(main_file.read_bytes() + {live_note!r})
    os.replace(tmp, main_file)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_exchange
raise SystemExit(manage_install.main())
"""
        dual_res = subprocess.run(
            [sys.executable, "-B", "-c", dual_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(dual_res.returncode, 1, dual_res.stdout + dual_res.stderr)
        self.assertIn("app/main.py", dual_res.stderr)
        self.assertEqual(main_path.read_bytes(), manage_install._trampoline_bytes() + live_note)
        preserved_dirs = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
        self.assertEqual(len(preserved_dirs), 1)
        archived_old = preserved_dirs[0] / ".preserved-concurrent-edit/app/main.py"
        self.assertEqual(archived_old.read_bytes(), old_main + old_note)
        self.assertIn(str(preserved_dirs[0]), dual_res.stderr)
        self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
        self.assertFalse((self.base / manage_install.TRANSACTION).exists())
        self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 3. Atomic fallback without hard links + in-place write.
        for target_kind, use_exdev in (("main", False), ("launcher", True)):
            with self.subTest(copyonly=target_kind, exdev=use_exdev):
                self.prefix = self.root / f"copyonly-inplace-{target_kind}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                watch_path = self.base / "app/main.py" if target_kind == "main" else self.launcher
                note = f"\n# copyonly inplace {target_kind}\n".encode("utf-8")
                copyonly_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
watch_file = prefix / ({manage_install.APP.as_posix()!r} + "/main.py" if {target_kind == "main"!r} else {manage_install.LAUNCHER.as_posix()!r})
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
fired = False

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def unsupported_link(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def check_volume(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if {use_exdev!r} and ((src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir))):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))

def w_rename(source, target):
    check_volume(source, target)
    orig_rename(source, target)

def w_exchange(source, target):
    global fired
    check_volume(source, target)
    if not fired and Path(target) == watch_file:
        fired = True
        fd = os.open(watch_file, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, {note!r})
            os.fsync(fd)
        finally:
            os.close(fd)
    orig_swap(source, target)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_exchange
os.link = unsupported_link
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                cp_res = subprocess.run(
                    [sys.executable, "-B", "-c", copyonly_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(cp_res.returncode, 1, cp_res.stdout + cp_res.stderr)
                self.assertIn("外部修改", cp_res.stderr)
                self.assertTrue(watch_path.read_bytes().endswith(note))
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 4. A descriptor opened before the exchange writes before the displaced file is verified.
        self.prefix = self.root / "open-fd-capture-write"
        self.install_previous_release()
        self.run_installed("--plain")
        main_path = self.base / "app/main.py"
        openfd_note = b"\n# open fd late write\n"
        openfd_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_swap = manage_install.rename_swap
fired = False

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def w_exchange(source, target):
    global fired
    if fired or Path(target) != main_file:
        return orig_swap(source, target)
    fired = True
    fd = os.open(main_file, os.O_WRONLY | os.O_APPEND)
    try:
        orig_swap(source, target)
        os.write(fd, {openfd_note!r})
        os.fsync(fd)
    finally:
        os.close(fd)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_exchange
raise SystemExit(manage_install.main())
"""
        openfd_res = subprocess.run(
            [sys.executable, "-B", "-c", openfd_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(openfd_res.returncode, 1, openfd_res.stdout + openfd_res.stderr)
        self.assertIn("外部修改", openfd_res.stderr)
        self.assertTrue(main_path.read_bytes().endswith(openfd_note))
        self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])

        # 5. Interruption just after the exchange keeps the new dispatcher callable and the old edit recoverable.
        self.prefix = self.root / "crash-after-modified-handoff"
        self.install_previous_release()
        main_path = self.base / "app/main.py"
        handoff_note = b"\n# note before crash in handoff\n"
        crash_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_swap = manage_install.rename_swap

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def w_exchange(source, target):
    if Path(target) == main_file:
        fd = os.open(main_file, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, {handoff_note!r})
            os.fsync(fd)
        finally:
            os.close(fd)
        orig_swap(source, target)
        os._exit(73)
    orig_swap(source, target)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_exchange
raise SystemExit(manage_install.main())
"""
        crashed = subprocess.run(
            [sys.executable, "-B", "-c", crash_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
        self.assertEqual(self.run_installed("--version").strip(), CURRENT)
        retried = self.manage("update", success=False)
        self.assertIn("外部修改", retried.stderr)
        self.assertTrue(main_path.read_bytes().endswith(handoff_note))
        self.assertFalse((self.base / manage_install.TRANSACTION).exists())
        self.assertFalse((self.base / "app/releases").exists())

    @staticmethod
    def _swap_probe(mode: str) -> str:
        """Drive both Darwin exchange paths with the same APFS swap and cross-volume failures."""
        if mode == "swap":
            return "manage_install.rename_swap = w_swap"
        assert mode == "enotsup"
        return """
def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_swap
"""

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 跨卷备份与扩展属性")
    def test_cross_volume_backup_xattr_eio_aborts_and_preserves_original(self):
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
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
        attr_name = b"com.example.fortune-acceptance"
        attr_value = b"private-backup-mark"
        attr2_name = b"com.example.fortune.qa.second"
        attr2_value = b"second-backup-mark"

        def put_xattr(path: Path, name: bytes = attr_name, val: bytes = attr_value) -> None:
            if setxattr(os.fsencode(path), name, val, len(val), 0, 1) != 0:
                self.skipTest("当前临时目录文件系统不支持扩展属性。")

        def read_xattr(path: Path, name: bytes = attr_name) -> bytes:
            size = getxattr(os.fsencode(path), name, None, 0, 0, 1)
            if size < 0:
                return b""
            buf = ctypes.create_string_buffer(size)
            got = getxattr(os.fsencode(path), name, buf, size, 0, 1)
            return buf.raw[:got] if got > 0 else b""

        # Positive EXDEV baseline: backup keeps bytes, 0700 mode, and both custom xattrs.
        self.prefix = self.root / "xattr-exdev-ok"
        self.install_previous_release()
        self.launcher.chmod(0o700)
        put_xattr(self.launcher, attr_name, attr_value)
        put_xattr(self.launcher, attr2_name, attr2_value)
        if read_xattr(self.launcher, attr_name) != attr_value or read_xattr(self.launcher, attr2_name) != attr2_value:
            self.skipTest("无法在临时目录读回扩展属性。")
        old_launcher_bytes = self.launcher.read_bytes()
        ok_driver = """
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
orig_rename = manage_install.rename_exclusive

def w_rename(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
        ok_res = subprocess.run(
            [sys.executable, "-B", "-c", ok_driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)
        (backup_dir,) = list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*"))
        backed_launcher = backup_dir / manage_install.LAUNCHER
        self.assertEqual(backed_launcher.read_bytes(), old_launcher_bytes)
        self.assertEqual(backed_launcher.stat().st_mode & 0o777, 0o700)
        self.assertEqual(read_xattr(backed_launcher, attr_name), attr_value)
        self.assertEqual(read_xattr(backed_launcher, attr2_name), attr2_value)
        self.manage("uninstall")

        # Single setxattr (target) AND single getxattr (listed source) EIO/ENOTSUP failures must abort cleanly.
        for op_kind, mode, err_code in (
            ("setxattr", "swap", errno.EIO),
            ("setxattr", "enotsup", errno.EIO),
            ("setxattr", "swap", errno.ENOTSUP),
            ("getxattr", "swap", errno.ENOTSUP),
            ("getxattr", "enotsup", errno.ENOTSUP),
        ):
            with self.subTest(op=op_kind, mode=mode, err_code=err_code):
                self.prefix = self.root / f"xattr-fail-{op_kind}-{mode}-{err_code}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                self.launcher.chmod(0o700)
                put_xattr(self.launcher, attr_name, attr_value)
                put_xattr(self.launcher, attr2_name, attr2_value)
                orig_launcher_bytes = self.launcher.read_bytes()
                orig_launcher_ino = self.launcher.lstat().st_ino
                fail_driver = f"""
import ctypes
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
pending_launcher = (prefix / manage_install.BASE / manage_install.TRANSACTION / manage_install.LAUNCHER).resolve()
orig_rename = manage_install.rename_exclusive
orig_cdll = ctypes.CDLL
target_attr = {attr_name!r}
inject_op = {op_kind!r}

orig_swap = manage_install.rename_swap

def check_volume(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))

def w_swap(source, target):
    check_volume(source, target)
    orig_swap(source, target)

{self._swap_probe(mode)}

def w_rename(source, target):
    check_volume(source, target)
    orig_rename(source, target)

class WrappedLibC:
    def __init__(self, inner):
        self._inner = inner
        orig_setxattr = inner.setxattr
        orig_getxattr = inner.getxattr

        class WrappedSetxattr:
            def __init__(self_fn):
                self_fn.argtypes = None
                self_fn.restype = ctypes.c_int

            def __call__(self_fn, path_b, name_b, value_p, size, pos, options):
                if (
                    inject_op == "setxattr"
                    and Path(os.fsdecode(path_b)).resolve() == pending_launcher
                    and bytes(name_b) == target_attr
                ):
                    ctypes.set_errno({err_code})
                    return -1
                if self_fn.argtypes is not None:
                    orig_setxattr.argtypes = self_fn.argtypes
                if self_fn.restype is not None:
                    orig_setxattr.restype = self_fn.restype
                return orig_setxattr(path_b, name_b, value_p, size, pos, options)

        class WrappedGetxattr:
            def __init__(self_fn):
                self_fn.argtypes = None
                self_fn.restype = ctypes.c_ssize_t

            def __call__(self_fn, path_b, name_b, value_p, size, pos, options):
                if (
                    inject_op == "getxattr"
                    # Fail the EXDEV backup copy, after the pre-exchange metadata copy.
                    and pending_launcher.is_file()
                    and bytes(name_b) == target_attr
                    and Path(os.fsdecode(path_b)).resolve().parent == bin_dir
                ):
                    ctypes.set_errno({err_code})
                    return -1
                if self_fn.argtypes is not None:
                    orig_getxattr.argtypes = self_fn.argtypes
                if self_fn.restype is not None:
                    orig_getxattr.restype = self_fn.restype
                return orig_getxattr(path_b, name_b, value_p, size, pos, options)

        self.setxattr = WrappedSetxattr()
        self.getxattr = WrappedGetxattr()

    def __getattr__(self, name):
        return getattr(self._inner, name)

def wrapped_cdll(name, *args, **kwargs):
    inner = orig_cdll(name, *args, **kwargs)
    if name is None:
        return WrappedLibC(inner)
    return inner

manage_install.rename_exclusive = w_rename
ctypes.CDLL = wrapped_cdll
raise SystemExit(manage_install.main())
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", fail_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("com.example.fortune-acceptance", res.stderr)
                self.assertIn("已恢复原版本", res.stderr)
                self.assertEqual(self.launcher.read_bytes(), orig_launcher_bytes)
                self.assertEqual(self.launcher.stat().st_mode & 0o777, 0o700)
                self.assertEqual(self.launcher.lstat().st_ino, orig_launcher_ino)
                self.assertEqual(read_xattr(self.launcher, attr_name), attr_value)
                self.assertEqual(read_xattr(self.launcher, attr2_name), attr2_value)
                self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)
                self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
                self.manage("uninstall")

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 跨卷分期切换")
    def test_cross_volume_update_interrupt_after_backup_commit_leaves_no_bin_temp(self):
        for mode in ("swap", "enotsup"):
            with self.subTest(mode=mode):
                self.prefix = self.root / f"split-after-backup-{mode}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                old_launcher_bytes = self.launcher.read_bytes()
                user_tool = self.prefix / "bin/user-custom-tool"
                user_tool_bytes = b"#!/bin/sh\necho user-tool\n"
                user_tool.write_bytes(user_tool_bytes)
                user_tool.chmod(0o755)

                driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
orig_rename = manage_install.rename_exclusive

orig_swap = manage_install.rename_swap

def check_volume(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))

def w_swap(source, target):
    check_volume(source, target)
    orig_swap(source, target)

{self._swap_probe(mode)}

def w_rename(source, target):
    check_volume(source, target)
    orig_rename(source, target)
    if Path(target).name.startswith(manage_install.BACKUP_PREFIX):
        os._exit(74)

manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 74, crashed.stdout + crashed.stderr)
                self.assertEqual(
                    sorted(p.name for p in (self.prefix / "bin").iterdir()),
                    ["user-custom-tool", self.launcher.name],
                )
                (backup_dir,) = list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*"))
                self.assertEqual((backup_dir / manage_install.LAUNCHER).read_bytes(), old_launcher_bytes)
                on_vol_archive = (
                    self.prefix
                    / manage_install.BIN_BACKUPS_DIR
                    / backup_dir.name
                    / manage_install.LAUNCHER
                )
                self.assertTrue(on_vol_archive.is_file())
                self.assertEqual(on_vol_archive.read_bytes(), old_launcher_bytes)
                retried = self.manage("update")
                self.assertIn("已安装的程序与当前源码一致", retried.stdout)
                self.assertEqual(
                    sorted(p.name for p in (self.prefix / "bin").iterdir()),
                    ["user-custom-tool", self.launcher.name],
                )
                self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                self.manage("uninstall")
                self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], ["user-custom-tool"])
                self.assertEqual(user_tool.read_bytes(), user_tool_bytes)
                self.assertEqual(user_tool.stat().st_mode & 0o777, 0o755)
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他恢复")
    def test_recovery_and_auto_rollback_preserve_concurrent_saves(self):
        # 1. Edit made AFTER _preflight_recovery_ops (both atomic rename & in-place) under swap and ENOTSUP.
        for mode in ("swap", "enotsup"):
            for write_kind in ("atomic", "inplace"):
                with self.subTest(recovery_after_preflight=mode, write_kind=write_kind):
                    self.prefix = self.root / f"rec-after-preflight-{mode}-{write_kind}"
                    self.install_previous_release()
                    self.run_installed("--plain")
                    state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                    crashed = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                            "update", "--prefix", str(self.prefix),
                        ],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    note = f"\n# edit after preflight {mode} {write_kind}\n".encode("utf-8")
                    rec_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_preflight = manage_install._preflight_recovery_ops

if {mode == "enotsup"!r}:
    def unsupported_swap(source, target):
        raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))
    manage_install._exchange_data = manage_install.rename_swap
    manage_install.rename_swap = unsupported_swap

def wrapped_preflight(*args, **kwargs):
    result = orig_preflight(*args, **kwargs)
    if {write_kind == "atomic"!r}:
        tmp = main_file.with_name(main_file.name + ".tmp-rec")
        payload = main_file.read_bytes() + {note!r}
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, main_file)
    else:
        fd = os.open(main_file, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, {note!r})
            os.fsync(fd)
        finally:
            os.close(fd)
    return result

manage_install._preflight_recovery_ops = wrapped_preflight
raise SystemExit(manage_install.main())
"""
                    res = subprocess.run(
                        [sys.executable, "-B", "-c", rec_driver, "update", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertIn("app/main.py", res.stderr)
                    self.assertTrue((self.base / "app/main.py").read_bytes().endswith(note))
                    (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                    self.assertTrue((preserved_dir / ".preserved-concurrent-edit/app/main.py").is_file())
                    self.assertIn(str(preserved_dir), res.stderr)
                    self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                    self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 2. Same-command auto-rollback after EIO at backup commit preserves concurrent edit made before rollback.
        for mode in ("swap", "enotsup"):
            with self.subTest(auto_rollback=mode):
                self.prefix = self.root / f"auto-rollback-save-{mode}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                note = f"\n# auto rollback save {mode}\n".encode("utf-8")
                rb_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_rename = manage_install.rename_exclusive
failed_once = False

if {mode == "enotsup"!r}:
    def unsupported_swap(source, target):
        raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))
    manage_install._exchange_data = manage_install.rename_swap
    manage_install.rename_swap = unsupported_swap

def w_rename(source, target):
    global failed_once
    if not failed_once and Path(target).name.startswith(manage_install.BACKUP_PREFIX):
        failed_once = True
        tmp = main_file.with_name(main_file.name + ".tmp-rb")
        payload = main_file.read_bytes() + {note!r}
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, main_file)
        raise OSError(errno.EIO, "fixture commit failed once")
    orig_rename(source, target)

manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                rb_res = subprocess.run(
                    [sys.executable, "-B", "-c", rb_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(rb_res.returncode, 1, rb_res.stdout + rb_res.stderr)
                self.assertIn("app/main.py", rb_res.stderr)
                self.assertIn("fixture commit failed once", rb_res.stderr)
                self.assertTrue((self.base / "app/main.py").read_bytes().endswith(note))
                (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                self.assertTrue((preserved_dir / ".preserved-concurrent-edit/app/main.py").is_file())
                self.assertIn(str(preserved_dir), rb_res.stderr)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 3. ENOTSUP + EXDEV launcher recovery from saved_launcher (both clean recovery and open-fd concurrent edit).
        for edit_during_exdev in (False, True):
            with self.subTest(enotsup_exdev_launcher_recovery=True, edit_during_exdev=edit_during_exdev):
                self.prefix = self.root / f"rec-enotsup-exdev-launcher-{edit_during_exdev}"
                self.install_previous_release()
                old_launcher_bytes = self.launcher.read_bytes()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                        "update", "--prefix", str(self.prefix),
                    ],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                new_launcher_bytes = self.launcher.read_bytes()
                note = b"\n# edit during enotsup+exdev launcher recovery\n"
                rollback_note = b"\n# edit on restored copy before reverse exchange\n"
                rec_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
live_launcher = (prefix / manage_install.LAUNCHER).resolve()
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
publish_count = 0

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def check_volume(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))

def w_rename(source, target):
    check_volume(source, target)
    orig_rename(source, target)

def w_exchange(source, target):
    global publish_count
    check_volume(source, target)
    if not {edit_during_exdev!r} or Path(target).resolve() != live_launcher:
        return orig_swap(source, target)
    publish_count += 1
    if publish_count == 1:
        fd = os.open(live_launcher, os.O_WRONLY | os.O_APPEND)
        try:
            orig_swap(source, target)
            os.write(fd, {note!r})
            os.fsync(fd)
        finally:
            os.close(fd)
    else:
        assert publish_count == 2
        with live_launcher.open("ab") as stream:
            stream.write({rollback_note!r})
        orig_swap(source, target)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_exchange
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", rec_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)
                if not edit_during_exdev:
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn("已恢复上次未完成", res.stdout)
                    self.assertIn("更新完成", res.stdout)
                    self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                    self.manage("uninstall")
                else:
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertIn("bin/今日运势", res.stderr)
                    self.assertEqual(self.launcher.read_bytes(), new_launcher_bytes + note)
                    (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                    self.assertTrue(
                        (preserved_dir / ".preserved-concurrent-edit" / manage_install.EXTERNAL_PRESERVED_RECORD).is_file()
                    )
                    (bin_preserved_launcher,) = list(
                        (self.prefix / manage_install.BIN_PRESERVED_DIR).glob(
                            f"{manage_install.PRESERVED_PREFIX}*/{manage_install.LAUNCHER.as_posix()}"
                        )
                    )
                    self.assertTrue(bin_preserved_launcher.is_file())
                    self.assertEqual(bin_preserved_launcher.read_bytes(), old_launcher_bytes + rollback_note)
                    self.assertIn(str(bin_preserved_launcher), res.stderr)
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])

        # 4. Cross-volume swap recovery (#13): two consecutive saves on live bin/今日运势 both survive.
        for write_kind in ("atomic", "inplace"):
            with self.subTest(cross_volume_two_saves_launcher=True, write_kind=write_kind):
                self.prefix = self.root / f"rec-exdev-two-saves-{write_kind}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                        "update", "--prefix", str(self.prefix),
                    ],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                edit1_note = f"\n# edit1 before first swap {write_kind}\n".encode("utf-8")
                edit2_note = f"\n# edit2 before rollback swap {write_kind}\n".encode("utf-8")
                rec_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
live_launcher = (prefix / manage_install.LAUNCHER).resolve()
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
launcher_swap_count = 0

def write_live_save(note: bytes) -> None:
    if {write_kind == "atomic"!r}:
        tmp = live_launcher.with_name(live_launcher.name + ".tmp-edit")
        payload = live_launcher.read_bytes() + note
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o755)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, live_launcher)
        assert live_launcher.read_bytes() == payload
    else:
        payload = live_launcher.read_bytes() + note
        fd = os.open(live_launcher, os.O_WRONLY | os.O_TRUNC)
        try:
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        assert live_launcher.read_bytes() == payload

def w_rename(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

def w_swap(source, target):
    global launcher_swap_count
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    if dst_p == live_launcher:
        launcher_swap_count += 1
        if launcher_swap_count == 1:
            write_live_save({edit1_note!r})
        elif launcher_swap_count == 2:
            write_live_save({edit2_note!r})
    orig_swap(source, target)

manage_install.rename_exclusive = w_rename
manage_install.rename_swap = w_swap
raise SystemExit(manage_install.main())
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", rec_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                self.assertTrue(self.launcher.read_bytes().endswith(edit1_note))
                (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                self.assertTrue(
                    (preserved_dir / ".preserved-concurrent-edit" / manage_install.EXTERNAL_PRESERVED_RECORD).is_file()
                )
                (archived_launcher,) = list(
                    (self.prefix / manage_install.BIN_PRESERVED_DIR).glob(
                        f"{manage_install.PRESERVED_PREFIX}*/{manage_install.LAUNCHER.as_posix()}"
                    )
                )
                self.assertTrue(archived_launcher.is_file())
                self.assertTrue(archived_launcher.read_bytes().endswith(edit2_note))
                self.assertIn(str(self.launcher), res.stderr)
                self.assertIn(str(archived_launcher), res.stderr)
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 5. Modifying pending/bin launcher during cross-volume copy (#13): never silently deleted or returning 0.
        for mode in ("swap", "enotsup"):
            for timing in ("before_copy", "after_copy"):
                with self.subTest(cross_volume_pending_copy_edit=True, mode=mode, timing=timing):
                    self.prefix = self.root / f"rec-exdev-pending-edit-{mode}-{timing}"
                    self.install_previous_release()
                    self.run_installed("--plain")
                    state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                    crashed = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                            "update", "--prefix", str(self.prefix),
                        ],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    note = f"\n# edited pending source during copy {mode} {timing}\n".encode("utf-8")
                    rec_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
saved_launcher = (prefix / manage_install.BASE / manage_install.TRANSACTION / manage_install.LAUNCHER).resolve()
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
orig_copy = manage_install._write_copy_with_metadata
edited = False

def edit_saved():
    global edited
    if edited:
        return
    edited = True
    payload = saved_launcher.read_bytes() + {note!r}
    fd = os.open(saved_launcher, os.O_WRONLY | os.O_TRUNC)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    assert saved_launcher.read_bytes() == payload

def w_swap(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        if {timing == "before_copy"!r} and src_p == saved_launcher:
            edit_saved()
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

def w_copy(source, target, raw):
    orig_copy(source, target, raw)
    if {timing == "after_copy"!r} and Path(source).resolve() == saved_launcher:
        edit_saved()

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
manage_install._write_copy_with_metadata = w_copy
raise SystemExit(manage_install.main())
"""
                    res = subprocess.run(
                        [sys.executable, "-B", "-c", rec_driver, "update", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                    self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                    self.assertIn(str(self.launcher), res.stderr)
                    if timing == "before_copy":
                        self.assertTrue(self.launcher.read_bytes().endswith(note))
                    else:
                        (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                        archived_launcher = preserved_dir / ".preserved-concurrent-edit/bin/今日运势"
                        self.assertTrue(archived_launcher.is_file())
                        self.assertTrue(archived_launcher.read_bytes().endswith(note))
                        self.assertIn(str(archived_launcher), res.stderr)
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                    self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 排他恢复")
    def test_open_fd_edit_after_publish_and_crash_recovers_across_all_actions(self):
        def crash_after_exchange(note: bytes) -> None:
            driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
main_file = prefix / manage_install.APP / "main.py"
orig_swap = manage_install.rename_swap

def unsupported_swap(source, target):
    raise OSError(errno.ENOTSUP, "Operation not supported", str(source), None, str(target))

def w_exchange(source, target):
    if Path(target) != main_file:
        return orig_swap(source, target)
    fd = os.open(main_file, os.O_WRONLY | os.O_APPEND)
    try:
        orig_swap(source, target)
        os.write(fd, {note!r})
        os.fsync(fd)
    finally:
        os.close(fd)
    os._exit(73)

manage_install.rename_swap = unsupported_swap
manage_install._exchange_data = w_exchange
os.link = unsupported_swap
raise SystemExit(manage_install.main())
"""
            crashed = subprocess.run(
                [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
            )
            self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
            self.assertEqual(self.run_installed("--version").strip(), CURRENT)

        note = b"\n# open fd note after publish before crash\n"
        for action in ("install", "update", "uninstall"):
            with self.subTest(action=action):
                self.prefix = self.root / f"fd-cut-crash-{action}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                main_path = self.base / "app/main.py"
                orig_old_main = main_path.read_bytes()
                crash_after_exchange(note)
                retried = self.manage(action, success=False)
                self.assertEqual(retried.returncode, 1, retried.stdout + retried.stderr)
                self.assertIn("app/main.py", retried.stderr)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual(main_path.read_bytes(), orig_old_main + note)
                self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

                # Once user reconciles/restores main.py, normal maintenance succeeds cleanly.
                main_path.write_bytes(orig_old_main)
                if action == "uninstall":
                    done = self.manage("uninstall")
                    self.assertIn("卸载完成", done.stdout)
                else:
                    done = self.manage("update")
                    self.assertIn("更新完成", done.stdout)
                    self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                    self.manage("uninstall")
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # Dual edit (#31): open-fd Edit A on old main.py + separate Edit B saved on live new main.py.
        note_a = b"\n# dual edit A on old main via open fd\n"
        note_b = b"\n# dual edit B on live new main before retry\n"
        for action in ("install", "update", "uninstall"):
            with self.subTest(dual_edit_action=action):
                self.prefix = self.root / f"fd-dual-edit-{action}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                main_path = self.base / "app/main.py"
                orig_old_main = main_path.read_bytes()
                crash_after_exchange(note_a)
                orig_new_main = main_path.read_bytes()
                main_path.write_bytes(orig_new_main + note_b)

                retried = self.manage(action, success=False)
                self.assertEqual(retried.returncode, 1, retried.stdout + retried.stderr)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual(main_path.read_bytes(), orig_new_main + note_b)
                (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                archived_main = preserved_dir / ".preserved-concurrent-edit/app/main.py"
                self.assertTrue(archived_main.is_file())
                self.assertEqual(archived_main.read_bytes(), orig_old_main + note_a)
                self.assertIn(str(main_path), retried.stderr)
                self.assertIn(str(archived_main), retried.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

                # Once the user reconciles both copies and restores live main.py to the 1.5.0 original,
                # install/update/uninstall proceeds cleanly while both state and preserved copies stay intact.
                main_path.write_bytes(orig_old_main)
                if action == "uninstall":
                    done = self.manage("uninstall")
                    self.assertIn("卸载完成", done.stdout)
                else:
                    done = self.manage("update")
                    self.assertIn("更新完成", done.stdout)
                    self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                    self.manage("uninstall")
                self.assertEqual(archived_main.read_bytes(), orig_old_main + note_a)
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 跨卷暂存清理")
    def test_cross_volume_transient_bin_unlink_eacces_retries_on_next_maintenance(self):
        # 1. Cross-volume interrupted-update recovery under swap and ENOTSUP.
        for mode in ("swap", "enotsup"):
            for next_action in ("update", "uninstall"):
                with self.subTest(recovery_exdev=True, mode=mode, next_action=next_action):
                    self.prefix = self.root / f"bin-eacces-rec-{mode}-{next_action}"
                    self.install_previous_release()
                    self.run_installed("--plain")
                    state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                    crashed = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                            "update", "--prefix", str(self.prefix),
                        ],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    new_launcher_bytes = self.launcher.read_bytes()
                    user_tool = self.prefix / "bin/user-custom-tool"
                    user_tool_bytes = b"#!/bin/sh\necho user-tool\n"
                    user_tool.write_bytes(user_tool_bytes)
                    user_tool.chmod(0o755)

                    driver = f"""
import errno
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
orig_unlink = Path.unlink
failed_once = False

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

def w_unlink(self_path, missing_ok=False):
    global failed_once
    if not failed_once and self_path.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX):
        failed_once = True
        raise PermissionError(errno.EACCES, "Operation not permitted", str(self_path))
    return orig_unlink(self_path, missing_ok=missing_ok)

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
Path.unlink = w_unlink
raise SystemExit(manage_install.main())
"""
                    upd = subprocess.run(
                        [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(upd.returncode, 0, upd.stdout + upd.stderr)
                    self.assertIn("已登记待下次维护重试清理", upd.stderr)
                    leftover_bins = [
                        p
                        for p in (self.prefix / "bin").iterdir()
                        if p.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX)
                    ]
                    self.assertEqual(len(leftover_bins), 1)
                    self.assertEqual(leftover_bins[0].read_bytes(), new_launcher_bytes)
                    cleanup_recs = list(self.base.glob(f"{manage_install.BIN_CLEANUP_PREFIX}*"))
                    self.assertEqual(len(cleanup_recs), 1)

                    follow = self.manage(next_action)
                    self.assertEqual(follow.returncode, 0, follow.stdout + follow.stderr)
                    self.assertEqual(list(self.base.glob(f"{manage_install.BIN_CLEANUP_PREFIX}*")), [])
                    self.assertEqual(
                        [p for p in (self.prefix / "bin").iterdir() if p.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX)],
                        [],
                    )
                    if next_action == "update":
                        self.assertEqual(
                            sorted(p.name for p in (self.prefix / "bin").iterdir()),
                            ["user-custom-tool", self.launcher.name],
                        )
                        self.manage("uninstall")
                    self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], ["user-custom-tool"])
                    self.assertEqual(user_tool.read_bytes(), user_tool_bytes)
                    self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 2. Uninstall transient EACCES on staged launcher cleanup, retried by install / uninstall.
        for next_action in ("install", "uninstall"):
            with self.subTest(uninstall_eacces=True, next_action=next_action):
                self.prefix = self.root / f"bin-eacces-uninstall-{next_action}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                old_launcher_bytes = self.launcher.read_bytes()
                uninst_driver = """
import errno
from pathlib import Path
from scripts import manage_install

orig_unlink = Path.unlink
failed_once = False

def w_unlink(self_path, missing_ok=False):
    global failed_once
    if not failed_once and self_path.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX):
        failed_once = True
        raise PermissionError(errno.EACCES, "Operation not permitted", str(self_path))
    return orig_unlink(self_path, missing_ok=missing_ok)

Path.unlink = w_unlink
raise SystemExit(manage_install.main())
"""
                uninst = subprocess.run(
                    [sys.executable, "-B", "-c", uninst_driver, "uninstall", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(uninst.returncode, 0, uninst.stdout + uninst.stderr)
                self.assertIn("已登记待下次维护重试清理", uninst.stderr)
                leftover_bins = [
                    p
                    for p in (self.prefix / "bin").iterdir()
                    if p.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX)
                ]
                self.assertEqual(len(leftover_bins), 1)
                self.assertEqual(leftover_bins[0].read_bytes(), old_launcher_bytes)
                self.assertEqual(len(list(self.base.glob(f"{manage_install.BIN_CLEANUP_PREFIX}*"))), 1)

                follow = self.manage(next_action, success=(next_action == "install"))
                if next_action == "uninstall":
                    self.assertIn("未找到普通安装清单", follow.stderr)
                self.assertEqual(list(self.base.glob(f"{manage_install.BIN_CLEANUP_PREFIX}*")), [])
                self.assertEqual(
                    [p for p in (self.prefix / "bin").iterdir() if p.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX)],
                    [],
                )
                if next_action == "install":
                    self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                    self.manage("uninstall")
                self.assertEqual(list((self.prefix / "bin").iterdir()), [])
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 3. If the registered bin file was modified externally before retry, keep it untouched and drop the record.
        self.prefix = self.root / "bin-eacces-tampered-preserved"
        self.install_previous_release()
        crashed_t = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                "update", "--prefix", str(self.prefix),
            ],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(crashed_t.returncode, 73, crashed_t.stdout + crashed_t.stderr)
        upd2 = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                """
import errno
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
orig_unlink = Path.unlink
failed_once = False

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

def w_unlink(self_path, missing_ok=False):
    global failed_once
    if not failed_once and self_path.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX):
        failed_once = True
        raise PermissionError(errno.EACCES, "Operation not permitted", str(self_path))
    return orig_unlink(self_path, missing_ok=missing_ok)

manage_install.rename_swap = w_swap
manage_install.rename_exclusive = w_rename
Path.unlink = w_unlink
raise SystemExit(manage_install.main())
""",
                "update", "--prefix", str(self.prefix),
            ],
            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(upd2.returncode, 0, upd2.stdout + upd2.stderr)
        (leftover,) = [
            p
            for p in (self.prefix / "bin").iterdir()
            if p.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX)
        ]
        tampered_bytes = b"#!/bin/sh\necho user-edited-note\n"
        leftover.write_bytes(tampered_bytes)
        next_upd = self.manage("update")
        self.assertIn("已保留原文件", next_upd.stderr)
        self.assertTrue(leftover.is_file())
        self.assertEqual(leftover.read_bytes(), tampered_bytes)
        self.assertEqual(list(self.base.glob(f"{manage_install.BIN_CLEANUP_PREFIX}*")), [])
        self.manage("uninstall")
        self.assertEqual(leftover.read_bytes(), tampered_bytes)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 跨卷并发校验")
    def test_cross_volume_equal_length_open_fd_edit_preserved_in_update_and_recovery(self):
        # 1. Forward cross-volume update under swap and ENOTSUP: open-fd edits (before archive,
        #    equal-length after copy before archive, right before backup commit, and growing)
        #    never get silently lost and always preserve original inode without leaving temp archives.
        for mode in ("swap", "enotsup"):
            for variant in ("before_archive", "after_copy_before_archive", "before_commit", "grow_after_copy"):
                with self.subTest(forward_exdev=True, mode=mode, variant=variant):
                    self.prefix = self.root / f"fd-samelen-fwd-{mode}-{variant}"
                    self.install_previous_release()
                    self.run_installed("--plain")
                    state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                    orig_bytes = self.launcher.read_bytes()
                    orig_ino = self.launcher.lstat().st_ino
                    if variant == "grow_after_copy":
                        edited_bytes = orig_bytes + b"\n# grew-after-copy\n"
                    else:
                        assert len(orig_bytes) >= 16
                        edited_bytes = orig_bytes[:-16] + b"\n# SAME-LEN-EDIT"
                        self.assertEqual(len(edited_bytes), len(orig_bytes))
                        self.assertNotEqual(edited_bytes, orig_bytes)

                    driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
live_launcher = (prefix / manage_install.LAUNCHER).resolve()
held_fd = os.open(live_launcher, os.O_RDWR)
held_ino = os.fstat(held_fd).st_ino
edited_bytes = {edited_bytes!r}
variant = {variant!r}
wrote = False

def find_held_archive(p_prefix: Path, backup_id):
    found = manage_install._find_launcher_archive(p_prefix, backup_id)
    if found is not None and found.lstat().st_ino == held_ino:
        return found
    return None

def apply_held_edit(target_path: Path) -> None:
    global wrote
    if wrote:
        return
    wrote = True
    os.lseek(held_fd, 0, os.SEEK_SET)
    os.write(held_fd, edited_bytes)
    os.fsync(held_fd)
    assert target_path.read_bytes() == edited_bytes

orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
orig_copy_meta = manage_install._write_copy_with_metadata
orig_archive = manage_install._archive_launcher_on_volume
orig_cleanup_staged = manage_install._cleanup_staged_launcher

def w_swap(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

def w_copy_meta(source, target, raw):
    orig_copy_meta(source, target, raw)
    if variant in ("after_copy_before_archive", "grow_after_copy") and Path(source).lstat().st_ino == held_ino:
        apply_held_edit(Path(source))

def w_archive(p_prefix, source, *, backup_id=None):
    if variant == "before_archive" and Path(source).lstat().st_ino == held_ino:
        apply_held_edit(Path(source))
    return orig_archive(p_prefix, source, backup_id=backup_id)

def w_cleanup_staged(p_prefix, journal, *, record_retry=False, archive_old_on_commit=False):
    if variant == "before_commit" and archive_old_on_commit:
        arch = find_held_archive(Path(p_prefix), journal.backup_id)
        if arch is not None:
            apply_held_edit(arch)
    return orig_cleanup_staged(
        p_prefix,
        journal,
        record_retry=record_retry,
        archive_old_on_commit=archive_old_on_commit,
    )

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
manage_install._write_copy_with_metadata = w_copy_meta
manage_install._archive_launcher_on_volume = w_archive
manage_install._cleanup_staged_launcher = w_cleanup_staged
try:
    raise SystemExit(manage_install.main())
finally:
    os.close(held_fd)
"""
                    res = subprocess.run(
                        [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                    self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                    self.assertFalse((self.prefix / manage_install.BIN_BACKUPS_DIR).exists())
                    self.assertEqual(self.launcher.read_bytes(), edited_bytes)
                    self.assertEqual(self.launcher.lstat().st_ino, orig_ino)
                    self.assertIn(str(self.launcher), res.stderr)
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                    self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 2. Cross-volume recovery preservation: equal-length open-fd edit after copy AND right after
        #    moving pending/bin/今日运势 to source-volume archive preserves edited bytes and exact inode.
        for mode in ("swap", "enotsup"):
            for timing in ("after_copy", "after_preserve_move"):
                with self.subTest(recovery_exdev_same_len=True, mode=mode, timing=timing):
                    self.prefix = self.root / f"fd-samelen-rec-{mode}-{timing}"
                    self.install_previous_release()
                    self.run_installed("--plain")
                    state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                    crashed = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                            "update", "--prefix", str(self.prefix),
                        ],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                    saved_launcher = self.base / manage_install.TRANSACTION / manage_install.LAUNCHER
                    saved_ino = saved_launcher.lstat().st_ino
                    saved_bytes = saved_launcher.read_bytes()
                    edited_saved = saved_bytes[:-16] + b"\n# REC-SAME-LEN!"
                    self.assertEqual(len(edited_saved), len(saved_bytes))

                    rec_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
saved_launcher = (prefix / manage_install.BASE / manage_install.TRANSACTION / manage_install.LAUNCHER).resolve()
held_fd = os.open(saved_launcher, os.O_RDWR)
edited_saved = {edited_saved!r}
timing = {timing!r}
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap
orig_preserve = manage_install._preserve_cross_volume_source
wrote = False

def apply_saved_edit(check_path: Path) -> None:
    global wrote
    if wrote:
        return
    wrote = True
    os.lseek(held_fd, 0, os.SEEK_SET)
    os.write(held_fd, edited_saved)
    os.fsync(held_fd)
    assert check_path.read_bytes() == edited_saved

def w_swap(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)
    if (
        timing == "after_preserve_move"
        and src_p == saved_launcher
        and dst_p.parent.parent.name.startswith(manage_install.PRESERVED_PREFIX)
    ):
        apply_saved_edit(Path(target))

def w_preserve(p_prefix, pending, source, expected_hash, rel_under_pending, *, external_preserved=None):
    if timing == "after_copy" and Path(source).resolve() == saved_launcher:
        apply_saved_edit(Path(source))
    return orig_preserve(
        p_prefix,
        pending,
        source,
        expected_hash,
        rel_under_pending,
        external_preserved=external_preserved,
    )

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
manage_install._preserve_cross_volume_source = w_preserve
try:
    raise SystemExit(manage_install.main())
finally:
    os.close(held_fd)
"""
                    res = subprocess.run(
                        [sys.executable, "-B", "-c", rec_driver, "update", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                    self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                    (preserved_dir,) = list(self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*"))
                    archived = preserved_dir / ".preserved-concurrent-edit/bin/今日运势"
                    self.assertTrue(archived.is_file())
                    self.assertEqual(archived.read_bytes(), edited_saved)
                    self.assertEqual(archived.lstat().st_ino, saved_ino)
                    self.assertIn(str(self.launcher), res.stderr)
                    self.assertIn(str(archived), res.stderr)
                    self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                    self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 跨卷恢复")
    def test_cross_volume_missing_live_launcher_recovers_across_all_actions(self):
        # Scenario A (#33): bin/今日运势 was moved aside by user while transaction holds the sole old
        # launcher on another volume (EXDEV between bin/ and share/). All 3 entrypoints must recover.
        for action in ("install", "update", "uninstall"):
            with self.subTest(user_moved_live_aside=True, action=action):
                self.prefix = self.root / f"missing-live-exdev-user-{action}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                        "update", "--prefix", str(self.prefix),
                    ],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                user_saved = self.launcher.with_name(f"{self.launcher.name}.saved-by-user")
                moved_bytes = self.launcher.read_bytes()
                self.launcher.rename(user_saved)
                self.assertFalse(self.launcher.exists())

                exdev_driver = """
import errno
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap

def w_swap(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

manage_install.rename_swap = w_swap
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", exdev_driver, action, "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertIn("已恢复上次未完成", res.stdout)
                self.assertNotIn("EXDEV", res.stderr)
                self.assertNotIn("Cross-device", res.stderr)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual(user_saved.read_bytes(), moved_bytes)
                if action == "install":
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    self.assertTrue(self.launcher.is_file())
                    self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
                    self.manage("update")
                    self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                    self.manage("uninstall")
                elif action == "update":
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn("更新完成", res.stdout)
                    self.assertTrue(self.launcher.is_file())
                    self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                    self.manage("uninstall")
                else:
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn("卸载完成", res.stdout)
                    self.assertFalse(self.launcher.exists())
                self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [user_saved.name])
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # Scenario B (#33): recover both old interrupted two-rename journals and
        # an interrupted atomic fallback that never vacates the public launcher.
        def recover_cross_volume(action: str, *, stop_after_exchange: bool = False):
            driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
live_launcher = (prefix / manage_install.LAUNCHER).resolve()
orig_rename = manage_install.rename_exclusive
orig_swap = manage_install.rename_swap

def check_volume(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))

def w_rename(source, target):
    check_volume(source, target)
    orig_rename(source, target)

def w_swap(source, target):
    check_volume(source, target)
    orig_swap(source, target)
    if {stop_after_exchange!r} and Path(target).resolve() == live_launcher:
        os._exit(74)

{self._swap_probe("enotsup")}
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
            return subprocess.run(
                [sys.executable, "-B", "-c", driver, action, "--prefix", str(self.prefix)],
                cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
            )

        cases = [(legacy, action) for legacy in (True, False) for action in ("install", "update", "uninstall")]
        for legacy, action in cases:
            with self.subTest(legacy_eviction=legacy, action=action):
                self.prefix = self.root / f"interrupted-exdev-restore-{legacy}-{action}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                        "update", "--prefix", str(self.prefix),
                    ],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)

                if legacy:
                    # Recreate the on-disk state left by old installers after live -> staged_slot.
                    pending = self.base / manage_install.TRANSACTION
                    journal = json.loads((pending / manage_install.JOURNAL).read_bytes())
                    staged = self.prefix / journal["staged_launcher"]
                    self.assertFalse(staged.exists())
                    self.launcher.rename(staged)
                    self.assertFalse(self.launcher.exists())
                else:
                    crashed2 = recover_cross_volume("update", stop_after_exchange=True)
                    self.assertEqual(crashed2.returncode, 74, crashed2.stdout + crashed2.stderr)
                    self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")

                res2 = recover_cross_volume(action)
                self.assertIn("已恢复上次未完成", res2.stdout)
                self.assertNotIn("EXDEV", res2.stderr)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual(
                    [p for p in (self.prefix / "bin").iterdir() if p.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX)],
                    [],
                )
                if action == "install":
                    self.assertEqual(res2.returncode, 1, res2.stdout + res2.stderr)
                    self.assertEqual(self.run_installed("--version").strip(), "今日运势 1.5.0")
                    self.manage("update")
                    self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                    self.manage("uninstall")
                elif action == "update":
                    self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
                    self.assertIn("更新完成", res2.stdout)
                    self.assertEqual(self.run_installed("--version").strip(), CURRENT)
                    self.manage("uninstall")
                else:
                    self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
                    self.assertIn("卸载完成", res2.stdout)
                    self.assertFalse(self.launcher.exists())
                self.assertEqual(list((self.prefix / "bin").iterdir()), [])
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipUnless(sys.platform == "darwin", "更新器使用 macOS 跨卷非破坏性归档与 SIGKILL 恢复")
    def test_cross_volume_sigkill_and_late_open_fd_writes_never_lose_edits(self):
        # 1. Forward cross-volume update + synced equal-length edit + real SIGKILL after archiving I_old
        #    (both bin<->share EXDEV and isolated-bin mountpoint EXDEV), retried by update/install/uninstall.
        fwd_kill_cases = [
            ("bin_share", "swap", "update"),
            ("bin_share", "enotsup", "update"),
            ("isolated_bin", "swap", "update"),
            ("isolated_bin", "swap", "install"),
            ("isolated_bin", "swap", "uninstall"),
            ("isolated_bin", "enotsup", "update"),
        ]
        for topology, mode, retry_action in fwd_kill_cases:
            with self.subTest(forward_sigkill=True, topology=topology, mode=mode, retry_action=retry_action):
                self.prefix = self.root / f"sigkill-fwd-{topology}-{mode}-{retry_action}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                orig_bytes = self.launcher.read_bytes()
                orig_ino = self.launcher.lstat().st_ino
                edit_tag = b"\n# KILL-FWD-SYNC!"
                edited_bytes = orig_bytes[: -len(edit_tag)] + edit_tag
                self.assertEqual(len(edited_bytes), len(orig_bytes))

                kill_driver = f"""
import errno
import os
import signal
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
live_launcher = (prefix / manage_install.LAUNCHER).resolve()
held_fd = os.open(live_launcher, os.O_RDWR)
edited_bytes = {edited_bytes!r}
topology = {topology!r}

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if topology == "isolated_bin":
        return src_p.is_relative_to(bin_dir) != dst_p.is_relative_to(bin_dir)
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
orig_archive = manage_install._archive_launcher_on_volume

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

def w_archive(p_prefix, source, *, backup_id=None):
    archived = orig_archive(p_prefix, source, backup_id=backup_id)
    os.lseek(held_fd, 0, os.SEEK_SET)
    os.write(held_fd, edited_bytes)
    os.fsync(held_fd)
    assert archived.read_bytes() == edited_bytes
    os.kill(os.getpid(), signal.SIGKILL)
    return archived

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
manage_install._archive_launcher_on_volume = w_archive
raise SystemExit(manage_install.main())
"""
                crashed = subprocess.run(
                    [sys.executable, "-B", "-c", kill_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, -int(getattr(signal, "SIGKILL")), crashed.stdout + crashed.stderr)

                retry_driver = f"""
import errno
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
topology = {topology!r}

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if topology == "isolated_bin":
        return src_p.is_relative_to(bin_dir) != dst_p.is_relative_to(bin_dir)
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                retried = subprocess.run(
                    [sys.executable, "-B", "-c", retry_driver, retry_action, "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(retried.returncode, 1, retried.stdout + retried.stderr)
                self.assertEqual(self.launcher.read_bytes(), edited_bytes)
                self.assertEqual(self.launcher.lstat().st_ino, orig_ino)
                self.assertIn(str(self.launcher), retried.stderr)
                self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                self.assertFalse((self.prefix / manage_install.BIN_BACKUPS_DIR).exists())
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual(list(self.base.parent.glob(f"{manage_install.BACKUP_PREFIX}*")), [])
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 2. Forward cross-volume update + continuing open-fd write AFTER commit (forward-late).
        for topology in ("bin_share", "isolated_bin"):
            for mode in ("swap", "enotsup"):
                with self.subTest(forward_late=True, topology=topology, mode=mode):
                    self.prefix = self.root / f"late-fwd-{topology}-{mode}"
                    self.install_previous_release()
                    self.run_installed("--plain")
                    state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                    orig_bytes = self.launcher.read_bytes()
                    orig_ino = self.launcher.lstat().st_ino
                    edit_tag = b"\n# LATE-FWD-OPEN!"
                    edited_bytes = orig_bytes[: -len(edit_tag)] + edit_tag
                    self.assertEqual(len(edited_bytes), len(orig_bytes))

                    late_driver = f"""
from contextlib import redirect_stdout
import errno
import io
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
live_launcher = (prefix / manage_install.LAUNCHER).resolve()
held_fd = os.open(live_launcher, os.O_RDWR)
orig_ino = os.fstat(held_fd).st_ino
edited_bytes = {edited_bytes!r}
topology = {topology!r}

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    if topology == "isolated_bin":
        return src_p.is_relative_to(bin_dir) != dst_p.is_relative_to(bin_dir)
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
buf = io.StringIO()
try:
    with redirect_stdout(buf):
        rc = manage_install.main()
    out_text = buf.getvalue()
    assert rc == 0, out_text
    arch_lines = [
        line.split("：", 1)[1].strip()
        for line in out_text.splitlines()
        if line.startswith("原启动器同卷归档：")
    ]
    assert len(arch_lines) == 1, out_text
    arch_path = Path(arch_lines[0])
    os.lseek(held_fd, 0, os.SEEK_SET)
    os.write(held_fd, edited_bytes)
    os.fsync(held_fd)
    assert arch_path.read_bytes() == edited_bytes
    assert arch_path.lstat().st_ino == orig_ino
    sys.stdout.write(out_text)
    raise SystemExit(rc)
finally:
    os.close(held_fd)
"""
                    res = subprocess.run(
                        [sys.executable, "-B", "-c", late_driver, "update", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn("原版本备份：", res.stdout)
                    self.assertIn("原启动器同卷归档：", res.stdout)
                    arch_str = next(
                        line.split("：", 1)[1].strip()
                        for line in res.stdout.splitlines()
                        if line.startswith("原启动器同卷归档：")
                    )
                    arch_path = Path(arch_str)
                    self.assertTrue(arch_path.is_file())
                    self.assertEqual(arch_path.read_bytes(), edited_bytes)
                    self.assertEqual(arch_path.lstat().st_ino, orig_ino)
                    self.assertEqual(
                        [p for p in (self.prefix / "bin").iterdir() if p.name.startswith(manage_install.STAGED_LAUNCHER_PREFIX)],
                        [],
                    )
                    resolved_prefix = self.prefix.resolve()
                    if topology == "bin_share":
                        self.assertTrue(arch_path.is_relative_to(resolved_prefix / manage_install.BIN_BACKUPS_DIR))
                        self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                    else:
                        self.assertTrue(arch_path.is_relative_to(resolved_prefix / "bin" / manage_install.BIN_BACKUPS_DIR))
                    self.manage("uninstall")
                    self.assertEqual(arch_path.read_bytes(), edited_bytes)
                    self.assertEqual(arch_path.lstat().st_ino, orig_ino)
                    self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 3. Cross-volume recovery + synced equal-length edit on pending/bin/今日运势 + real SIGKILL
        #    right before AND right after moving it to the on-volume preserved archive.
        rec_kill_cases = [
            ("swap", "before_preserve_rename", "update"),
            ("swap", "before_preserve_rename", "install"),
            ("swap", "before_preserve_rename", "uninstall"),
            ("swap", "after_preserve_rename", "update"),
            ("enotsup", "before_preserve_rename", "update"),
            ("enotsup", "after_preserve_rename", "update"),
        ]
        for mode, kill_point, retry_action in rec_kill_cases:
            with self.subTest(recovery_sigkill=True, mode=mode, kill_point=kill_point, retry_action=retry_action):
                self.prefix = self.root / f"sigkill-rec-{mode}-{kill_point}-{retry_action}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                        "update", "--prefix", str(self.prefix),
                    ],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                saved_launcher = self.base / manage_install.TRANSACTION / manage_install.LAUNCHER
                saved_ino = saved_launcher.lstat().st_ino
                old_bytes = saved_launcher.read_bytes()
                edited_saved = old_bytes[:-16] + b"\n# KILL-REC-LEN!"
                self.assertEqual(len(edited_saved), len(old_bytes))

                rec_kill_driver = f"""
import errno
import os
import signal
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
saved_launcher = (prefix / manage_install.BASE / manage_install.TRANSACTION / manage_install.LAUNCHER).resolve()
held_fd = os.open(saved_launcher, os.O_RDWR)
edited_saved = {edited_saved!r}
kill_point = {kill_point!r}

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    is_preserve_move = (
        src_p == saved_launcher
        and dst_p.parent.parent.name.startswith(manage_install.PRESERVED_PREFIX)
    )
    if is_preserve_move and kill_point == "before_preserve_rename":
        os.lseek(held_fd, 0, os.SEEK_SET)
        os.write(held_fd, edited_saved)
        os.fsync(held_fd)
        assert saved_launcher.read_bytes() == edited_saved
        os.kill(os.getpid(), signal.SIGKILL)
    orig_rename(source, target)
    if is_preserve_move and kill_point == "after_preserve_rename":
        os.lseek(held_fd, 0, os.SEEK_SET)
        os.write(held_fd, edited_saved)
        os.fsync(held_fd)
        assert dst_p.read_bytes() == edited_saved
        os.kill(os.getpid(), signal.SIGKILL)

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                crashed2 = subprocess.run(
                    [sys.executable, "-B", "-c", rec_kill_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed2.returncode, -int(getattr(signal, "SIGKILL")), crashed2.stdout + crashed2.stderr)

                retry_rec_driver = f"""
import errno
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                retried = subprocess.run(
                    [sys.executable, "-B", "-c", retry_rec_driver, retry_action, "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(retried.returncode, 1, retried.stdout + retried.stderr)
                self.assertEqual(self.launcher.read_bytes(), old_bytes)
                self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                matching_preserved = [
                    d
                    for d in self.base.parent.glob(f"{manage_install.PRESERVED_PREFIX}*")
                    if (d / ".preserved-concurrent-edit" / manage_install.LAUNCHER).is_file()
                ]
                self.assertEqual(len(matching_preserved), 1, matching_preserved)
                archived = matching_preserved[0] / ".preserved-concurrent-edit" / manage_install.LAUNCHER
                self.assertEqual(archived.read_bytes(), edited_saved)
                self.assertEqual(archived.lstat().st_ino, saved_ino)
                self.assertIn(str(archived), retried.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 4. Cross-volume recovery + continuing open-fd write on pending/bin/今日运势 AFTER recovery completes.
        for mode in ("swap", "enotsup"):
            with self.subTest(recovery_late=True, mode=mode):
                self.prefix = self.root / f"late-rec-{mode}"
                self.install_previous_release()
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        """
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
live_receipt = prefix / manage_install.RECEIPT
orig_swap = manage_install.rename_swap

def stop_on_receipt(s, t):
    orig_swap(s, t)
    if Path(t) == live_receipt:
        os._exit(73)

manage_install.rename_swap = stop_on_receipt
raise SystemExit(manage_install.main())
""",
                        "update", "--prefix", str(self.prefix),
                    ],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stdout + crashed.stderr)
                saved_launcher = self.base / manage_install.TRANSACTION / manage_install.LAUNCHER
                saved_ino = saved_launcher.lstat().st_ino
                old_bytes = saved_launcher.read_bytes()
                edit_tag = b"\n# LATE-REC-OPEN!"
                edited_saved = old_bytes[: -len(edit_tag)] + edit_tag
                self.assertEqual(len(edited_saved), len(old_bytes))

                rec_late_driver = f"""
from contextlib import redirect_stdout
import errno
import io
import os
import sys
from pathlib import Path
from scripts import manage_install

prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
share_dir = (prefix / "share").resolve()
saved_launcher = (prefix / manage_install.BASE / manage_install.TRANSACTION / manage_install.LAUNCHER).resolve()
held_fd = os.open(saved_launcher, os.O_RDWR)
saved_ino = os.fstat(held_fd).st_ino
edited_saved = {edited_saved!r}

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    return (src_p.is_relative_to(bin_dir) and dst_p.is_relative_to(share_dir)) or (
        src_p.is_relative_to(share_dir) and dst_p.is_relative_to(bin_dir)
    )

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
buf = io.StringIO()
try:
    with redirect_stdout(buf):
        rc = manage_install.main()
    out_text = buf.getvalue()
    assert rc == 0, out_text
    arch_lines = [
        line.split("：", 1)[1].strip()
        for line in out_text.splitlines()
        if line.startswith("跨卷恢复已保留原启动器对象至：")
    ]
    assert len(arch_lines) == 1, out_text
    arch_path = Path(arch_lines[0])
    os.lseek(held_fd, 0, os.SEEK_SET)
    os.write(held_fd, edited_saved)
    os.fsync(held_fd)
    assert arch_path.read_bytes() == edited_saved
    assert arch_path.lstat().st_ino == saved_ino
    sys.stdout.write(out_text)
    raise SystemExit(rc)
finally:
    os.close(held_fd)
"""
                res = subprocess.run(
                    [sys.executable, "-B", "-c", rec_late_driver, "update", "--prefix", str(self.prefix)],
                    cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertIn("跨卷恢复已保留原启动器对象至：", res.stdout)
                self.assertIn("更新完成", res.stdout)
                arch_str = next(
                    line.split("：", 1)[1].strip()
                    for line in res.stdout.splitlines()
                    if line.startswith("跨卷恢复已保留原启动器对象至：")
                )
                arch_path = Path(arch_str)
                self.assertEqual(arch_path.read_bytes(), edited_saved)
                self.assertEqual(arch_path.lstat().st_ino, saved_ino)
                self.manage("uninstall")
                self.assertEqual(arch_path.read_bytes(), edited_saved)
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipUnless(sys.platform == "darwin", "验证 macOS 权限与扩展属性在回滚与流恢复下的保留")
    def test_concurrent_rollback_and_restore_stream_preserve_mode_and_xattrs_under_umasks(self):
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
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
        attr_name = b"com.example.fortune.audit-label"
        attr_value = b"owner audit label"

        def put_xattr(path: Path) -> None:
            if setxattr(os.fsencode(path), attr_name, attr_value, len(attr_value), 0, 1) != 0:
                self.skipTest("当前临时目录文件系统不支持扩展属性。")

        def read_xattr(path: Path) -> bytes:
            size = getxattr(os.fsencode(path), attr_name, None, 0, 0, 1)
            if size < 0:
                return b""
            buf = ctypes.create_string_buffer(size)
            got = getxattr(os.fsencode(path), attr_name, buf, size, 0, 1)
            return buf.raw[:got] if got > 0 else b""

        # 1. End-to-end cross-volume concurrent edit + rollback (both immediate and after SIGKILL)
        #    under umask 022 and 077 preserves 0775 mode, custom xattr, bytes, and original inode.
        for mask in (0o022, 0o077):
            for mode in ("swap", "enotsup"):
                for via_sigkill in (False, True):
                    with self.subTest(umask=oct(mask), mode=mode, via_sigkill=via_sigkill):
                        self.prefix = self.root / f"umask34-e2e-{mask:03o}-{mode}-{via_sigkill}"
                        self.install_previous_release()
                        self.run_installed("--plain")
                        state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                        self.launcher.chmod(0o775)
                        put_xattr(self.launcher)
                        if read_xattr(self.launcher) != attr_value:
                            self.skipTest("无法在临时目录读回扩展属性。")
                        self.assertEqual(stat.S_IMODE(self.launcher.lstat().st_mode), 0o775)
                        orig_bytes = self.launcher.read_bytes()
                        orig_ino = self.launcher.lstat().st_ino
                        edit_tag = b"\n# XATTR-UMASK34!"
                        edited_bytes = orig_bytes[: -len(edit_tag)] + edit_tag
                        self.assertEqual(len(edited_bytes), len(orig_bytes))

                        driver = f"""
import errno
import os
import signal
import sys
from pathlib import Path
from scripts import manage_install

os.umask({mask})
prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()
live_launcher = (prefix / manage_install.LAUNCHER).resolve()
held_fd = os.open(live_launcher, os.O_RDWR)
edited_bytes = {edited_bytes!r}

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    return src_p.is_relative_to(bin_dir) != dst_p.is_relative_to(bin_dir)

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive
orig_archive = manage_install._archive_launcher_on_volume

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

def w_archive(p_prefix, source, *, backup_id=None):
    archived = orig_archive(p_prefix, source, backup_id=backup_id)
    os.lseek(held_fd, 0, os.SEEK_SET)
    os.write(held_fd, edited_bytes)
    os.fsync(held_fd)
    assert archived.read_bytes() == edited_bytes
    if {via_sigkill!r}:
        os.kill(os.getpid(), signal.SIGKILL)
    return archived

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
manage_install._archive_launcher_on_volume = w_archive
try:
    raise SystemExit(manage_install.main())
finally:
    os.close(held_fd)
"""
                        res = subprocess.run(
                            [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
                            cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                        )
                        if via_sigkill:
                            self.assertEqual(res.returncode, -int(getattr(signal, "SIGKILL")), res.stdout + res.stderr)
                            retry_driver = f"""
import errno
import os
import sys
from pathlib import Path
from scripts import manage_install

os.umask({mask})
prefix = manage_install.prefix_path(sys.argv[sys.argv.index("--prefix") + 1])
bin_dir = (prefix / "bin").resolve()

def crosses(source, target):
    src_p = Path(source).resolve()
    dst_p = Path(target).resolve()
    return src_p.is_relative_to(bin_dir) != dst_p.is_relative_to(bin_dir)

orig_swap = manage_install.rename_swap
orig_rename = manage_install.rename_exclusive

def w_swap(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_swap(source, target)

def w_rename(source, target):
    if crosses(source, target):
        raise OSError(errno.EXDEV, "Invalid cross-device link", str(source), None, str(target))
    orig_rename(source, target)

{self._swap_probe(mode)}
manage_install.rename_exclusive = w_rename
raise SystemExit(manage_install.main())
"""
                            final_res = subprocess.run(
                                [sys.executable, "-B", "-c", retry_driver, "update", "--prefix", str(self.prefix)],
                                cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=30,
                            )
                        else:
                            final_res = res

                        self.assertEqual(final_res.returncode, 1, final_res.stdout + final_res.stderr)
                        self.assertEqual(self.launcher.read_bytes(), edited_bytes)
                        self.assertEqual(stat.S_IMODE(self.launcher.lstat().st_mode), 0o775)
                        self.assertEqual(self.launcher.lstat().st_ino, orig_ino)
                        self.assertEqual(read_xattr(self.launcher), attr_value)
                        self.assertEqual([p.name for p in (self.prefix / "bin").iterdir()], [self.launcher.name])
                        self.assertFalse((self.prefix / manage_install.BIN_BACKUPS_DIR).exists())
                        self.assertFalse((self.base / manage_install.TRANSACTION).exists())
                        self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

        # 2. Direct _restore_unlinked_stream and _unlink_verified_file post-unlink race under umask 022 and 077.
        for mask in (0o022, 0o077):
            with self.subTest(restore_stream_umask=oct(mask)):
                sample_dir = self.root / f"restore-stream-{mask:03o}"
                sample_dir.mkdir()
                target_a = sample_dir / "direct-launcher"
                target_a.write_bytes(b"initial-direct-payload\n")
                target_a.chmod(0o775)
                put_xattr(target_a)
                if read_xattr(target_a) != attr_value:
                    self.skipTest("无法在临时目录读回扩展属性。")

                old_umask = os.umask(mask)
                try:
                    with target_a.open("r+b") as stream_a:
                        target_a.unlink()
                        stream_a.seek(0)
                        stream_a.write(b"modified-direct-payload\n")
                        stream_a.truncate()
                        stream_a.flush()
                        os.fsync(stream_a.fileno())
                        info_a = os.fstat(stream_a.fileno())
                        restored_a = manage_install._restore_unlinked_stream(stream_a, target_a, info_a)
                    self.assertEqual(restored_a, target_a)
                    self.assertEqual(target_a.read_bytes(), b"modified-direct-payload\n")
                    self.assertEqual(stat.S_IMODE(target_a.lstat().st_mode), 0o775)
                    self.assertEqual(read_xattr(target_a), attr_value)

                    target_b = sample_dir / "race-launcher"
                    orig_b = b"initial-race-payload\n"
                    edited_b = b"edited!-race-payload\n"
                    target_b.write_bytes(orig_b)
                    target_b.chmod(0o775)
                    put_xattr(target_b)
                    info_b = target_b.lstat()
                    item_b = manage_install._VerifiedFile(
                        rel=target_b.name,
                        rel_path=Path(target_b.name),
                        dev=info_b.st_dev,
                        ino=info_b.st_ino,
                        size=info_b.st_size,
                        mtime_ns=info_b.st_mtime_ns,
                        ctime_ns=info_b.st_ctime_ns,
                        expected_kind="file",
                        expected_hash=manage_install.digest(orig_b),
                    )
                    held_fd = os.open(target_b, os.O_RDWR)
                    try:
                        orig_unlink = Path.unlink

                        def w_unlink(self_path, missing_ok=False):
                            try:
                                watched = self_path.lstat().st_ino == item_b.ino
                            except OSError:
                                watched = False
                            orig_unlink(self_path, missing_ok=missing_ok)
                            if watched:
                                os.lseek(held_fd, 0, os.SEEK_SET)
                                os.write(held_fd, edited_b)
                                os.fsync(held_fd)

                        with patch.object(Path, "unlink", w_unlink):
                            issue = manage_install._unlink_verified_file(sample_dir, item_b, verify_identity=True)
                    finally:
                        os.close(held_fd)
                    self.assertEqual(issue, target_b.name)
                    self.assertEqual(target_b.read_bytes(), edited_b)
                    self.assertEqual(stat.S_IMODE(target_b.lstat().st_mode), 0o775)
                    self.assertEqual(read_xattr(target_b), attr_value)
                finally:
                    os.umask(old_umask)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接与隔离目录清理")
    def test_double_interruption_during_launcher_update_leaves_no_hidden_bin_artifacts(self):
        # Simulate update replacing LAUNCHER, interrupted after launcher swap, then
        # interrupted a second time inside _unlink_verified_file for staged_launcher.
        alt_python = self.root / "alt_python_for_double_kill"
        alt_python.symlink_to(sys.executable)

        windows = [
            "after_link_guard",
            "after_quarantine_rename",
            "after_quarantine_unlink",
            "after_remove_empty_quarantine",
            "concurrent_edit_after_quarantine_unlink",
        ]
        for window in windows:
            for retry_action in ("update", "uninstall"):
                with self.subTest(window=window, retry_action=retry_action):
                    self.prefix = self.root / f"double-kill-{window}-{retry_action}"
                    self.manage("install")
                    self.run_installed("--plain")
                    state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}

                    # Kill #1: interrupt launcher-replacing update right after swapping LAUNCHER.
                    kill1_driver = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from scripts import manage_install

orig_retire = manage_install.retire_change
def stop_at_retire(*args, **kwargs):
    os._exit(99)

with patch.object(manage_install, "retire_change", side_effect=stop_at_retire):
    manage_install.main()
"""
                    k1 = subprocess.run(
                        [sys.executable, "-B", "-c", kill1_driver, "update", "--prefix", str(self.prefix)],
                        cwd=ROOT, env=dict(self.env, PYTHON=str(alt_python)),
                        text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(k1.returncode, 99, k1.stdout + k1.stderr)
                    journal = manage_install._parse_journal(self.base / manage_install.TRANSACTION)
                    assert journal.staged_launcher is not None
                    staged_name = Path(journal.staged_launcher).name
                    self.assertEqual(
                        [p.name for p in (self.prefix / "bin").iterdir()],
                        [self.launcher.name],
                    )

                    edited_payload = b"#!/bin/sh\n# concurrently edited staged launcher\n"
                    held_fd = os.open(self.launcher, os.O_RDWR) if window == "concurrent_edit_after_quarantine_unlink" else None
                    try:
                        # Kill #2: retry update (which runs recover_change -> retire_change ->
                        # _cleanup_staged_launcher), interrupted at each bin/ hidden-file window.
                        kill2_script = f"""
import os, sys, tempfile
from pathlib import Path
from scripts import manage_install

staged_name = {staged_name!r}
window = {window!r}
held_fd = {held_fd!r}
edited_payload = {edited_payload!r}

orig_link = os.link
orig_mkdtemp = tempfile.mkdtemp
orig_rename = manage_install.rename_exclusive
orig_unlink = Path.unlink
orig_rmdir = Path.rmdir
saw_staged_quarantine = False

def h_mkdtemp(*args, **kwargs):
    d = orig_mkdtemp(*args, **kwargs)
    if window == "after_link_guard" and Path(d).name.startswith(f".{{staged_name}}.unlink-"):
        os._exit(98)
    return d

def h_rename(src, dst):
    global saw_staged_quarantine
    orig_rename(src, dst)
    if Path(src).name == staged_name and Path(dst).parent.name.startswith(f".{{staged_name}}.unlink-"):
        saw_staged_quarantine = True
        if window == "after_quarantine_rename":
            os._exit(98)

def h_unlink(self_p, missing_ok=False):
    orig_unlink(self_p, missing_ok=missing_ok)
    if saw_staged_quarantine and self_p.name == staged_name and self_p.parent.name.startswith(f".{{staged_name}}.unlink-"):
        if window == "after_quarantine_unlink":
            os._exit(98)
        if window == "concurrent_edit_after_quarantine_unlink":
            os.lseek(held_fd, 0, os.SEEK_SET)
            os.truncate(held_fd, 0)
            os.write(held_fd, edited_payload)
            os.fsync(held_fd)
            os._exit(98)

def h_rmdir(self_p):
    orig_rmdir(self_p)
    if window == "after_remove_empty_quarantine" and self_p.name.startswith(f".{{staged_name}}.unlink-"):
        os._exit(98)

tempfile.mkdtemp = h_mkdtemp
manage_install.rename_exclusive = h_rename
Path.unlink = h_unlink
Path.rmdir = h_rmdir
manage_install.main()
"""
                        k2 = subprocess.run(
                            [sys.executable, "-B", "-c", kill2_script, "update", "--prefix", str(self.prefix)],
                            cwd=ROOT, env=dict(self.env, PYTHON=str(alt_python)),
                            pass_fds=([held_fd] if held_fd is not None else ()),
                            text=True, capture_output=True, timeout=30,
                        )
                    finally:
                        if held_fd is not None:
                            os.close(held_fd)
                    self.assertEqual(k2.returncode, 98, k2.stdout + k2.stderr)

                    # Confirm hidden files were actually created in bin/ by Kill #2.
                    bin_entries = [p.name for p in (self.prefix / "bin").iterdir()]
                    self.assertTrue(
                        any(
                            n.startswith(".daily-fortune-unlink-guard-")
                            or n.startswith(f".{staged_name}.unlink-")
                            for n in bin_entries
                        ),
                        bin_entries,
                    )

                    # Retry recovery via update or uninstall (using manage_install.main).
                    retry_res = self.manage(retry_action, env=dict(self.env, PYTHON=str(alt_python)))
                    self.assertEqual(retry_res.returncode, 0, retry_res.stdout + retry_res.stderr)

                    bin_after = [p.name for p in (self.prefix / "bin").iterdir()]
                    if retry_action == "uninstall":
                        self.assertEqual(bin_after, [])
                    else:
                        self.assertEqual(bin_after, [self.launcher.name])
                    if window == "concurrent_edit_after_quarantine_unlink":
                        preserved = [
                            p
                            for p in self.prefix.rglob("*")
                            if (
                                p.is_file()
                                and p.parent.name.startswith(manage_install.UNLINK_PRESERVED_PREFIX)
                                and p.read_bytes() == edited_payload
                            )
                        ]
                        self.assertEqual(len(preserved), 1)
                        self.assertIn(str(preserved[0]), retry_res.stderr)
                    self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接与隔离目录清理")
    def test_orphan_bin_unlink_artifacts_cleaned_while_preserving_last_link_and_user_files(self):
        for action in ("update", "uninstall"):
            with self.subTest(action=action):
                self.prefix = self.root / f"orphan-bin-clean-{action}"
                self.manage("install")
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}
                bin_dir = self.prefix / "bin"
                user_tool = bin_dir / "user-helper"
                user_tool.write_text("#!/bin/sh\necho user\n", encoding="utf-8")

                # Case A: pair of hardlinked orphans pointing only to each other across guard + quarantine.
                paired_payload = b"#!/bin/sh\n# paired orphan last copy\n"
                q_staged = bin_dir / f"..daily-fortune-launcher-{'a' * 32}.unlink-abcd1234"
                q_staged.mkdir()
                q_staged_file = q_staged / f"{manage_install.STAGED_LAUNCHER_PREFIX}{'a' * 32}"
                q_staged_file.write_bytes(paired_payload)
                g_paired = bin_dir / f".daily-fortune-unlink-guard-{'b' * 32}-{q_staged_file.name}"
                os.link(q_staged_file, g_paired)

                # Case B: standalone guard for main launcher (st_nlink == 1) nested inside guard quarantine.
                nested_payload = b"#!/bin/sh\n# standalone nested guard\n"
                g_name = f".daily-fortune-unlink-guard-{'c' * 32}-{self.launcher.name}"
                q_guard = bin_dir / f".{g_name}.unlink-ef90"
                q_guard.mkdir()
                (q_guard / g_name).write_bytes(nested_payload)
                keep_note = q_guard / "unrelated-note.txt"
                keep_note.write_text("user note in quarantine dir", encoding="utf-8")

                # Case C: empty quarantine dir for staged launcher.
                q_empty = bin_dir / f"..daily-fortune-launcher-{'d' * 32}.unlink-empty"
                q_empty.mkdir()

                res = self.manage(action)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

                remaining_hidden = [
                    p.name
                    for p in bin_dir.iterdir()
                    if p.name.startswith(".daily-fortune-unlink-guard-")
                    or (p.name.startswith(".") and ".unlink-" in p.name and p.name != q_guard.name)
                ]
                self.assertEqual(remaining_hidden, [])
                self.assertFalse((q_guard / g_name).exists())
                self.assertEqual(keep_note.read_text(encoding="utf-8"), "user note in quarantine dir")
                self.assertFalse(q_staged.exists())
                self.assertFalse(q_empty.exists())
                self.assertEqual(user_tool.read_text(encoding="utf-8"), "#!/bin/sh\necho user\n")

                preserved_contents = {
                    p.read_bytes(): p
                    for p in self.prefix.rglob("*")
                    if p.is_file() and p.parent.name.startswith(manage_install.UNLINK_PRESERVED_PREFIX)
                }
                self.assertIn(paired_payload, preserved_contents)
                self.assertIn(nested_payload, preserved_contents)
                self.assertIn(str(preserved_contents[paired_payload]), res.stderr)
                self.assertIn(str(preserved_contents[nested_payload]), res.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接保护")
    def test_guard_replaced_after_last_name_archive_is_preserved_without_loss(self):
        # Case 1: concurrent atomic replacement right after _preserve_launcher_last_name links guard.
        self.prefix = self.root / "guard-replace-e2e"
        self.manage("install")
        bin_dir = self.prefix / manage_install.LAUNCHER.parent
        guard = bin_dir / f".daily-fortune-unlink-guard-{'a' * 32}-{manage_install.LAUNCHER.name}"
        old_payload = b"#!/bin/sh\n# archived old guard payload\n"
        new_payload = b"#!/bin/sh\n# newly saved replacement at guard path\n"
        guard.write_bytes(old_payload)

        driver = f"""
import os, sys, tempfile
from pathlib import Path
from scripts import manage_install

guard = Path({str(guard)!r})
new_payload = {new_payload!r}
orig_emit = manage_install._emit_unlink_preserved_notice
replaced = False

def replace_on_emit(target):
    global replaced
    orig_emit(target)
    if not replaced and target.name == manage_install.LAUNCHER.name:
        replaced = True
        fd, tmp_name = tempfile.mkstemp(prefix=".replace-", dir=str(guard.parent))
        try:
            os.write(fd, new_payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, guard)

manage_install._emit_unlink_preserved_notice = replace_on_emit
raise SystemExit(manage_install.main())
"""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", driver, "update", "--prefix", str(self.prefix)],
            cwd=ROOT,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("保护名路径已被替换", proc.stderr)
        self.assertIn(str(guard), proc.stderr)
        self.assertTrue(guard.is_file())
        self.assertEqual(guard.read_bytes(), new_payload)
        preserved_old = [
            p
            for p in self.prefix.rglob("*")
            if (
                p.is_file()
                and p.parent.name.startswith(manage_install.UNLINK_PRESERVED_PREFIX)
                and p.read_bytes() == old_payload
            )
        ]
        self.assertEqual(len(preserved_old), 1)
        self.assertTrue((preserved_old[0].parent / manage_install.UNLINK_PRESERVED_NOTICE).is_file())
        self.assertEqual(
            len([p for p in self.prefix.rglob("*") if p.is_file() and p.read_bytes() == new_payload]),
            1,
        )

        # Case 2: guard is replaced right before _preserve_launcher_last_name stats it.
        guard2 = bin_dir / f".daily-fortune-unlink-guard-{'b' * 32}-{manage_install.LAUNCHER.name}"
        old_payload2 = b"#!/bin/sh\n# old before preserve\n"
        new_payload2 = b"#!/bin/sh\n# new before preserve\n"
        guard2.write_bytes(old_payload2)
        real_preserve = manage_install._preserve_launcher_last_name
        swapped = False

        def swap_before_preserve(prefix_arg, source_arg):
            nonlocal swapped
            if source_arg == guard2 and not swapped:
                swapped = True
                guard2.unlink()
                guard2.write_bytes(new_payload2)
            return real_preserve(prefix_arg, source_arg)

        with (
            patch.object(manage_install, "_preserve_launcher_last_name", side_effect=swap_before_preserve),
            redirect_stderr(io.StringIO()),
        ):
            issue2 = manage_install._cleanup_bin_guard_file(self.prefix, guard2, None, keep_last_name=True)
        self.assertTrue(swapped)
        self.assertEqual(issue2, "保护名路径已被替换")
        self.assertEqual(guard2.read_bytes(), new_payload2)

        # Case 3: _unlink_verified_file detects same-bytes replacement inode after last-name archive.
        staged_rel = manage_install.LAUNCHER.parent / f"{manage_install.STAGED_LAUNCHER_PREFIX}{'c' * 32}"
        staged = self.prefix / staged_rel
        same_bytes = b"#!/bin/sh\necho same bytes different inode\n"
        staged.write_bytes(same_bytes)
        staged_item = manage_install._VerifiedFile.from_stat(
            staged_rel,
            staged.lstat(),
            rel=staged_rel.as_posix(),
            expected_hash=manage_install.digest(same_bytes),
        )
        orig_emit = manage_install._emit_unlink_preserved_notice
        created_guard: Optional[Path] = None
        new_guard_inode: Optional[tuple[int, int]] = None

        def replace_guard_same_bytes(target):
            nonlocal created_guard, new_guard_inode
            orig_emit(target)
            guards = list(bin_dir.glob(f".daily-fortune-unlink-guard-*-{staged.name}"))
            self.assertEqual(len(guards), 1)
            created_guard = guards[0]
            fd, tmp_name = tempfile.mkstemp(prefix=".same-bytes-", dir=str(bin_dir))
            try:
                os.write(fd, same_bytes)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, created_guard)
            info = created_guard.lstat()
            new_guard_inode = (info.st_dev, info.st_ino)

        with (
            patch.object(manage_install, "_emit_unlink_preserved_notice", side_effect=replace_guard_same_bytes),
            redirect_stderr(io.StringIO()),
        ):
            issue3 = manage_install._unlink_verified_file(
                self.prefix,
                staged_item,
                verify_identity=True,
                prefix=self.prefix,
            )
        self.assertIsNotNone(issue3)
        assert issue3 is not None and created_guard is not None and new_guard_inode is not None
        self.assertIn("保护名路径已被替换", issue3)
        self.assertTrue(created_guard.is_file())
        self.assertEqual(created_guard.read_bytes(), same_bytes)
        cur_info = created_guard.lstat()
        self.assertEqual((cur_info.st_dev, cur_info.st_ino), new_guard_inode)

    @unittest.skipIf(sys.platform == "win32", "使用 POSIX shell 入口脚本")
    def test_installer_entrypoints_work_when_site_packages_has_scripts_package(self):
        venv_dir = self.root / "shadow-venv"
        venv.EnvBuilder(symlinks=True, with_pip=False).create(venv_dir)
        venv_python = venv_dir / "bin/python"
        purelib = Path(
            subprocess.check_output(
                [str(venv_python), "-I", "-B", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                cwd=self.root,
                text=True,
                timeout=30,
            ).strip()
        )
        shadow_pkg = purelib / "scripts"
        shadow_pkg.mkdir(parents=True, exist_ok=True)
        (shadow_pkg / "__init__.py").write_text("SHADOWED = True\n", encoding="utf-8")

        shadow_probe = subprocess.run(
            [str(venv_python), "-I", "-B", "-c", "import scripts; print(scripts.__file__)"],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(shadow_probe.returncode, 0, shadow_probe.stdout + shadow_probe.stderr)
        self.assertEqual(Path(shadow_probe.stdout.strip()).resolve(), (shadow_pkg / "__init__.py").resolve())

        shadow_env = dict(self.env, PYTHON=str(venv_python))
        for script in ("install.sh", "update.sh", "uninstall.sh"):
            help_res = subprocess.run(
                ["/bin/sh", str(ROOT / script), "--help"],
                cwd=self.root,
                env=shadow_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(help_res.returncode, 0, help_res.stdout + help_res.stderr)

        direct_help = subprocess.run(
            [str(venv_python), "-I", "-B", str(MANAGER), "--help"],
            cwd=self.root,
            env=shadow_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(direct_help.returncode, 0, direct_help.stdout + direct_help.stderr)

        self.prefix = self.root / "shadowed-prefix"
        inst_res = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), "--prefix", str(self.prefix)],
            cwd=self.root,
            env=shadow_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(inst_res.returncode, 0, inst_res.stdout + inst_res.stderr)
        self.assertEqual(self.run_installed("--version").strip(), CURRENT)

        upd_res = subprocess.run(
            ["/bin/sh", str(ROOT / "update.sh"), "--prefix", str(self.prefix)],
            cwd=self.root,
            env=shadow_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(upd_res.returncode, 0, upd_res.stdout + upd_res.stderr)

        uninst_res = subprocess.run(
            ["/bin/sh", str(ROOT / "uninstall.sh"), "--prefix", str(self.prefix)],
            cwd=self.root,
            env=shadow_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(uninst_res.returncode, 0, uninst_res.stdout + uninst_res.stderr)

    @unittest.skipIf(sys.platform == "win32", "需要 POSIX 同卷硬链接与隔离目录清理")
    def test_orphan_bin_cleanup_gates_on_managed_installation_and_handles_all_interruption_paths(self):
        # Subtest A: unmanaged directory keeps guard-like and quarantine-like user files intact.
        for action in ("update", "uninstall"):
            with self.subTest(unmanaged_action=action):
                unmanaged = self.root / f"unmanaged-{action}"
                q_manual = unmanaged / "bin" / f".{manage_install.LAUNCHER.name}.unlink-manual"
                q_manual.mkdir(parents=True)
                manual_file = q_manual / manage_install.LAUNCHER.name
                manual_bytes = b"#!/bin/sh\necho user manual backup\n"
                manual_file.write_bytes(manual_bytes)
                sibling = unmanaged / "bin/keep-sibling.txt"
                sibling_bytes = b"keep unrelated file\n"
                sibling.write_bytes(sibling_bytes)
                guard_like = unmanaged / "bin" / f".daily-fortune-unlink-guard-{'e' * 32}-{manage_install.LAUNCHER.name}"
                guard_bytes = b"#!/bin/sh\necho user guard-like file\n"
                guard_like.write_bytes(guard_bytes)

                res = subprocess.run(
                    [sys.executable, "-I", "-B", str(MANAGER), action, "--prefix", str(unmanaged)],
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("未确认受管安装或恢复记录", res.stderr)
                self.assertEqual(manual_file.read_bytes(), manual_bytes)
                self.assertEqual(sibling.read_bytes(), sibling_bytes)
                self.assertEqual(guard_like.read_bytes(), guard_bytes)
                self.assertFalse(list(unmanaged.rglob(f"{manage_install.UNLINK_PRESERVED_PREFIX}*")))

        unmanaged_inst = self.root / "unmanaged-install"
        q_manual_i = unmanaged_inst / "bin" / f".{manage_install.LAUNCHER.name}.unlink-manual"
        q_manual_i.mkdir(parents=True)
        manual_file_i = q_manual_i / manage_install.LAUNCHER.name
        manual_file_i.write_bytes(b"#!/bin/sh\necho manual during install\n")
        guard_like_i = unmanaged_inst / "bin" / f".daily-fortune-unlink-guard-{'f' * 32}-{manage_install.LAUNCHER.name}"
        guard_like_i.write_bytes(b"#!/bin/sh\necho user guard during install\n")
        inst_res = subprocess.run(
            [sys.executable, "-I", "-B", str(MANAGER), "install", "--prefix", str(unmanaged_inst)],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(inst_res.returncode, 0, inst_res.stdout + inst_res.stderr)
        self.assertIn("未确认受管安装或恢复记录", inst_res.stderr)
        self.assertEqual(manual_file_i.read_bytes(), b"#!/bin/sh\necho manual during install\n")
        self.assertEqual(guard_like_i.read_bytes(), b"#!/bin/sh\necho user guard during install\n")
        self.assertFalse(list(unmanaged_inst.rglob(f"{manage_install.UNLINK_PRESERVED_PREFIX}*")))

        # Subtest B: interrupted initial install leaving staged launcher guard is cleaned by install/update/uninstall.
        for retry_action in ("install", "update", "uninstall"):
            with self.subTest(interrupted_initial_retry=retry_action):
                self.prefix = self.root / f"init-install-bin-guard-{retry_action}"
                kill1_driver = """
import os, sys
from pathlib import Path
from scripts import manage_install

orig_rename = manage_install.rename_exclusive
def stop_at_tx(src, dst):
    orig_rename(src, dst)
    if Path(dst).name == manage_install.TRANSACTION:
        os._exit(73)

manage_install.rename_exclusive = stop_at_tx
manage_install.main()
"""
                k1 = subprocess.run(
                    [sys.executable, "-B", "-c", kill1_driver, "install", "--prefix", str(self.prefix)],
                    cwd=ROOT,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(k1.returncode, 73, k1.stdout + k1.stderr)
                journal = manage_install._parse_journal(self.base / manage_install.TRANSACTION)
                assert journal.staged_launcher is not None
                staged_name = Path(journal.staged_launcher).name
                bin_dir = self.prefix / "bin"
                init_guard = bin_dir / f".daily-fortune-unlink-guard-{'7' * 32}-{staged_name}"
                init_guard_payload = b"#!/bin/sh\n# guard left on interrupted initial install\n"
                init_guard.write_bytes(init_guard_payload)
                init_q = bin_dir / f".{staged_name}.unlink-init1"
                init_q.mkdir()

                retry = self.manage(retry_action)
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                bin_after = [p.name for p in bin_dir.iterdir()]
                self.assertEqual(bin_after, [] if retry_action == "uninstall" else [self.launcher.name])
                self.assertTrue(
                    any(
                        p.is_file() and p.read_bytes() == init_guard_payload
                        for p in self.prefix.rglob(f"{manage_install.UNLINK_PRESERVED_PREFIX}*/*")
                    )
                )

        # Subtest C: double-interrupted uninstall leaving COMMITTED_MARKER + orphan guard/quarantine in bin/.
        for retry_action in ("uninstall", "install", "update"):
            with self.subTest(double_interrupted_uninstall_retry=retry_action):
                self.prefix = self.root / f"double-kill-uninstall-{retry_action}"
                self.manage("install")
                self.run_installed("--plain")
                state_before = {p.name: p.read_bytes() for p in (self.base / "state").iterdir()}

                kill1_uninstall = """
import os
from pathlib import Path
from scripts import manage_install

orig_rename = manage_install.rename_exclusive
def stop_after_cleanup_rename(src, dst):
    orig_rename(src, dst)
    if Path(dst).name.startswith(manage_install.CLEANUP_PREFIX):
        os._exit(74)

manage_install.rename_exclusive = stop_after_cleanup_rename
manage_install.main()
"""
                k1 = subprocess.run(
                    [sys.executable, "-B", "-c", kill1_uninstall, "uninstall", "--prefix", str(self.prefix)],
                    cwd=ROOT,
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(k1.returncode, 74, k1.stdout + k1.stderr)
                self.assertFalse((self.prefix / manage_install.RECEIPT).exists())
                self.assertTrue((self.base / manage_install.COMMITTED_MARKER).is_file())

                # Leave an orphan guard + empty quarantine in bin/ (simulating Kill #2 during unlink).
                bin_dir = self.prefix / "bin"
                bin_dir.mkdir(exist_ok=True)
                orphan_guard = bin_dir / f".daily-fortune-unlink-guard-{'9' * 32}-{manage_install.LAUNCHER.name}"
                guard_payload = b"#!/bin/sh\n# orphan guard after committed uninstall\n"
                orphan_guard.write_bytes(guard_payload)
                empty_q = bin_dir / f".{manage_install.STAGED_LAUNCHER_PREFIX}{'8' * 32}.unlink-kill2"
                empty_q.mkdir()

                retry = subprocess.run(
                    [sys.executable, "-I", "-B", str(MANAGER), retry_action, "--prefix", str(self.prefix)],
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(
                    retry.returncode,
                    1 if retry_action == "update" else 0,
                    retry.stdout + retry.stderr,
                )
                bin_after = [p.name for p in bin_dir.iterdir()]
                self.assertEqual(bin_after, [self.launcher.name] if retry_action == "install" else [])
                self.assertTrue(
                    any(
                        p.is_file() and p.read_bytes() == guard_payload
                        for p in self.prefix.rglob(f"{manage_install.UNLINK_PRESERVED_PREFIX}*/*")
                    )
                )
                self.assertEqual({p.name: p.read_bytes() for p in (self.base / "state").iterdir()}, state_before)


if __name__ == "__main__":
    unittest.main()
