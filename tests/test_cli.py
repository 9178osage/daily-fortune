import errno
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import timedelta
from typing import Optional, TYPE_CHECKING
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from unittest.mock import patch

if sys.platform != "win32":
    import fcntl
    import pty
    import select
    import struct
    import termios
    import time

if TYPE_CHECKING:
    import fcntl
    import pty
    import select
    import struct
    import termios
    import time

from daily_fortune.compact import summarize
from daily_fortune.draw_memory import DRAW_HISTORY_DAYS, DrawMemoryError, daily_draw
from daily_fortune.engine import generate
from daily_fortune.identity import IdentityError, load_identity, state_directory
from daily_fortune.render import clusters, display_width, render, render_compact, wrap

ROOT = Path(__file__).resolve().parents[1]
USER = "0123456789abcdef0123456789abcdef"
DAY = date(2026, 11, 8)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fortune-test-")
        self.state = Path(self.temp.name) / "中文 状态"
        self.env = dict(os.environ, DAILY_FORTUNE_HOME=str(self.state), COLUMNS="76")

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args, isolated=True, **env):
        python_flags = ["-I", "-B"] if isolated else ["-B"]
        return subprocess.run([sys.executable, *python_flags, str(ROOT / "main.py"), *args],
                              env=dict(self.env, **env), capture_output=True, encoding="utf-8")

    def test_process_restarts_and_fresh_zsh_same_day(self):
        expected = self.run_cli("--date", "2026-11-08", "--plain")
        self.assertEqual(expected.returncode, 0, expected.stderr)
        for seed in ("0", "42", "random"):
            actual = self.run_cli("--date", "2026-11-08", "--plain", isolated=False, PYTHONHASHSEED=seed)
            self.assertEqual(actual.returncode, 0, actual.stderr)
            self.assertEqual(actual.stdout, expected.stdout)
        if Path("/bin/zsh").exists():
            for _ in range(2):
                shell = subprocess.run(["/bin/zsh", "-f", "-c", 'exec "$1" -I -B "$2" --plain --date 2026-11-08',
                                        "fortune-test", sys.executable, str(ROOT / "main.py")],
                                       env=self.env, capture_output=True, encoding="utf-8")
                self.assertEqual(shell.returncode, 0, shell.stderr)
                self.assertEqual(shell.stdout, expected.stdout)
        tomorrow = self.run_cli("--date", "2026-11-09", "--plain")
        self.assertNotEqual(tomorrow.stdout, expected.stdout)

    def _verify_local_draw_matches_window(self, zone, state, read_today=None):
        def default_today():
            return subprocess.check_output(
                [sys.executable, "-c", "from datetime import date; print(date.today())"],
                env=dict(self.env, TZ=zone),
                text=True,
            ).strip()

        read_today = read_today or default_today
        local_before = read_today()
        output = self.run_cli("--plain", TZ=zone, DAILY_FORTUNE_HOME=state)
        local_after = read_today()
        self.assertIn("符卡：", output.stdout)
        candidate_days = (local_before,) if local_before == local_after else (local_before, local_after)
        expected = {
            self.run_cli("--plain", "--date", day, TZ=zone, DAILY_FORTUNE_HOME=state).stdout
            for day in candidate_days
        }
        self.assertIn(output.stdout, expected)

    def test_local_date_and_utc_boundary(self):
        # TZ is read by each new process; compare against dates sampled before and after.
        zones = ("Pacific/Kiritimati", "America/Los_Angeles", "Etc/GMT+12") if os.name != "nt" else ("",)
        for zone in zones:
            state = str(self.state / zone.replace("/", "-"))
            self._verify_local_draw_matches_window(zone, state)

    def test_local_date_verification_handles_midnight_rollover_without_redraw(self):
        zone = "UTC" if os.name != "nt" else ""
        draw_day = DAY.isoformat()
        day_before = (DAY - timedelta(days=1)).isoformat()
        day_after = (DAY + timedelta(days=1)).isoformat()
        orig_run_cli = self.run_cli
        for pair in ((day_before, draw_day), (draw_day, day_after)):
            with self.subTest(pair=pair):
                state = str(self.state / ("rollover-" + "-".join(pair)))
                readings = iter(pair)
                draw_calls = 0

                def wrapped_run_cli(*args, **env):
                    nonlocal draw_calls
                    if "--date" not in args:
                        draw_calls += 1
                        return orig_run_cli(*args, "--date", draw_day, **env)
                    return orig_run_cli(*args, **env)

                with patch.object(self, "run_cli", side_effect=wrapped_run_cli):
                    self._verify_local_draw_matches_window(
                        zone, state, read_today=lambda seq=readings: next(seq),
                    )
                self.assertEqual(draw_calls, 1)

    def test_help_version_and_invalid_date_do_not_create_state(self):
        for args in (("--help",), ("--version",), ("--date", "2026-02-30"),
                     ("--date", "20261108"), ("--date", "2026-1-01"), ("--unknown",)):
            result = self.run_cli(*args, isolated=False, LC_ALL="C", PYTHONUTF8="0", PYTHONIOENCODING="ascii")
            self.assertEqual(result.returncode, 0 if args[0] in ("--help", "--version") else 2)
            self.assertFalse(self.state.exists())

    def test_closed_output_pipe_exits_quietly(self):
        for args in (("--help",), ("--version",), ("--full",), ()):
            with self.subTest(args=args):
                read_fd, write_fd = os.pipe()
                os.close(read_fd)
                try:
                    process = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "main.py"), *args],
                                             env=self.env, stdout=write_fd, stderr=subprocess.PIPE, timeout=10)
                finally:
                    os.close(write_fd)
                self.assertEqual(process.returncode, 0)
                self.assertEqual(process.stderr, b"")
        self.assertIn("符卡：", self.run_cli().stdout)

    def test_closed_error_pipe_uses_argument_exit_status(self):
        for args in (("--unknown",), ("--date", "2026-02-30")):
            with self.subTest(args=args):
                read_fd, write_fd = os.pipe()
                os.close(read_fd)
                try:
                    process = subprocess.run(
                        [sys.executable, "-I", "-B", str(ROOT / "main.py"), *args],
                        env=self.env, stdout=subprocess.PIPE, stderr=write_fd, timeout=10,
                    )
                finally:
                    os.close(write_fd)
                self.assertEqual(process.returncode, 2)

    def _verify_daily_draw_memory(self, zone, state, read_today=None):
        def default_today():
            return subprocess.check_output(
                [sys.executable, "-c", "from datetime import date; print(date.today())"],
                env=dict(self.env, TZ=zone),
                text=True,
            ).strip()

        read_today = read_today or default_today
        before = read_today()
        self.assertIn("卦盘总览", self.run_cli("--full", TZ=zone, DAILY_FORTUNE_HOME=state).stdout)
        first = self.run_cli(TZ=zone, DAILY_FORTUNE_HOME=state)
        after_first = read_today()
        self.assertIn("符卡：", first.stdout)
        candidate_days = (before,) if before == after_first else (before, after_first)
        previews = {
            day: self.run_cli("--date", day, TZ=zone, DAILY_FORTUNE_HOME=state).stdout
            for day in candidate_days
        }
        matched_days = [day for day, output in previews.items() if output == first.stdout]
        self.assertTrue(matched_days, (first.stdout, candidate_days))
        drawn_day = matched_days[-1]
        before_repeat = after_first
        repeat = self.run_cli("--plain", TZ=zone, DAILY_FORTUNE_HOME=state)
        after_repeat = read_today()
        self.assertEqual(repeat.returncode, 0)
        if before_repeat == after_repeat == drawn_day:
            self.assertTrue(repeat.stdout.startswith("同日诸元未变，前卦仍可用 ("))
            self.assertNotIn("符卡：", repeat.stdout)
        elif repeat.stdout.startswith("同日诸元未变，前卦仍可用 ("):
            self.assertNotIn("符卡：", repeat.stdout)
        else:
            repeat_days = (
                (before_repeat,) if before_repeat == after_repeat else (before_repeat, after_repeat)
            )
            repeat_previews = {
                self.run_cli("--plain", "--date", day, TZ=zone, DAILY_FORTUNE_HOME=state).stdout
                for day in repeat_days
            }
            self.assertIn(repeat.stdout, repeat_previews)
            follow_up = self.run_cli("--plain", TZ=zone, DAILY_FORTUNE_HOME=state)
            self.assertTrue(follow_up.stdout.startswith("同日诸元未变，前卦仍可用 ("))
        self.assertEqual(
            self.run_cli("--date", drawn_day, TZ=zone, DAILY_FORTUNE_HOME=state).stdout,
            previews[drawn_day],
        )

    @unittest.skipIf(os.name == "nt", "需要在启动前关闭 POSIX 文件描述符")
    def test_streams_closed_before_startup_never_cause_tracebacks(self):
        def run(closed, *args, **streams):
            return subprocess.run(
                [sys.executable, "-I", "-B", str(ROOT / "main.py"), *args],
                env=self.env, encoding="utf-8", preexec_fn=lambda: os.close(closed), **streams,
            )

        pipe = subprocess.PIPE
        no_output = run(1, stderr=pipe)
        self.assertEqual((no_output.returncode, no_output.stderr), (1, "今日运势：无法输出报告：标准输出已关闭。\n"))
        self.assertEqual(run(1, "--help", stderr=pipe).returncode, 0)
        self.assertEqual(run(2, "--bogus", stdout=pipe).returncode, 2)
        # Nothing was shown, so today's draw must still be available.
        self.assertEqual(list(self.state.glob("drawn-*")), [])

        master, slave = pty.openpty()  # type: ignore[attr-defined]
        try:
            no_input = run(0, stdout=slave, stderr=pipe)
            shown = os.read(master, 65536).decode("utf-8")
        finally:
            os.close(slave)
            os.close(master)
        self.assertEqual((no_input.returncode, no_input.stderr), (0, ""))
        self.assertIn("符卡：", shown)
        self.assertNotIn("回车收阵", shown)

    def test_daily_draw_memory(self):
        first_zone = "Pacific/Kiritimati"
        self._verify_daily_draw_memory(first_zone, str(self.state))

        driver = """
from datetime import date as real_date
import os
import sys
from daily_fortune import cli

fake_today = real_date.fromisoformat(os.environ["FORTUNE_TEST_TODAY"])

class ControlledDate(real_date):
    @classmethod
    def today(cls):
        return fake_today

cli.date = ControlledDate
raise SystemExit(cli.main(sys.argv[1:]))
"""
        for label, timeline in (
            ("rollover-before-first-draw", ("2026-11-07", "2026-11-08", "2026-11-08", "2026-11-08")),
            (
                "rollover-before-repeat",
                ("2026-11-08", "2026-11-08", "2026-11-08", "2026-11-09", "2026-11-09"),
            ),
        ):
            with self.subTest(case=label):
                state_dir = self.state / label
                clock = iter(timeline)
                current_day = next(clock)

                def read_controlled_today():
                    return current_day

                def run_controlled_cli(*args, **env):
                    nonlocal current_day
                    if "--date" not in args:
                        current_day = next(clock)
                    test_env = dict(self.env, FORTUNE_TEST_TODAY=current_day, **env)
                    return subprocess.run(
                        [sys.executable, "-B", "-c", driver, *args],
                        cwd=ROOT,
                        env=test_env,
                        capture_output=True,
                        encoding="utf-8",
                    )

                with patch.object(self, "run_cli", side_effect=run_controlled_cli):
                    self._verify_daily_draw_memory(
                        first_zone,
                        str(state_dir),
                        read_today=read_controlled_today,
                    )
                if label == "rollover-before-first-draw":
                    self.assertTrue((state_dir / "drawn-2026-11-08").exists())
                    self.assertFalse((state_dir / "drawn-2026-11-07").exists())
                else:
                    self.assertTrue((state_dir / "drawn-2026-11-08").exists())
                    self.assertTrue((state_dir / "drawn-2026-11-09").exists())

    @unittest.skipIf(os.name == "nt", "Windows 不使用 IANA TZ 环境变量切换本地时区")
    def test_daily_draw_date_rollover(self):
        first = self.run_cli(TZ="Pacific/Kiritimati")
        self.assertIn("符卡：", first.stdout)
        self.assertIn("符卡：", self.run_cli(TZ="Etc/GMT+12").stdout)
        self.assertIn("同日诸元未变", self.run_cli(TZ="Pacific/Kiritimati").stdout)

    def test_concurrent_daily_draw_only_prints_one_card(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: self.run_cli(), range(8)))
        self.assertTrue(all(result.returncode == 0 for result in results))
        self.assertEqual(sum("符卡：" in result.stdout for result in results), 1)
        self.assertEqual(sum("同日诸元未变" in result.stdout for result in results), 7)

    def test_default_compact_card_and_plain(self):
        args = ("--date", "2026-11-08")
        result = self.run_cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 7)
        self.assertRegex(lines[0], r"^穷观阵推演已毕，本座取[坎艮坤巽兑离乾]势 \(")
        self.assertNotIn("我", result.stdout)
        self.assertIn("仅供娱乐", lines[0])
        for line, label in zip(lines[1:4], ("财运", "桃花运", "事业运")):
            self.assertRegex(line, rf"^{label}：(?:[1-9][0-9]?|100)$")
        self.assertRegex(lines[4], r"^符卡：.+「.+」$")
        self.assertRegex(lines[5], r"^点评：(凶|末吉|平|小吉|中吉|大吉)。")
        self.assertIn("宜", lines[5])
        self.assertIn("不宜", lines[5])
        self.assertRegex(lines[6], r"^[★☆]{7}$")
        plain = self.run_cli(*args, "--plain").stdout.splitlines()
        self.assertEqual(plain, [*lines[:-1], f"{lines[-1].count('★')}/7"])

    def test_plain_pipe_utf8_and_complete_sections(self):
        result = self.run_cli("--full", "--plain", isolated=False,
                              LC_ALL="C", PYTHONUTF8="0", PYTHONIOENCODING="ascii")
        self.assertEqual(result.returncode, 0, result.stderr)
        for title in ("卦盘总览", "今日兆象", "赛博黄历", "卦签解读", "太卜寄语", "仅供娱乐"):
            self.assertIn(title, result.stdout)
        self.assertNotIn("\x1b", result.stdout)
        self.assertIn("穷观阵", result.stdout)
        self.assertIn("本座", result.stdout)
        self.assertIn("暂忌", result.stdout)
        self.assertNotIn("我", result.stdout)
        self.assertNotIn("🔮", result.stdout)
        self.assertNotIn("★", result.stdout)
        self.assertNotIn("\x1b", self.run_cli().stdout)

    def test_full_report_renders_generated_fields(self):
        report = generate(date(2026, 11, 8), USER)
        rendered = render(report, width=78, plain=True).replace("\n", "")
        expected = (
            *(score.note for score in report.scores),
            report.meaning,
            report.interpretation,
            report.message,
            report.weekday_note,
            *(activity.reason for activity in report.suitable + report.avoid),
        )
        for text in expected:
            with self.subTest(text=text):
                self.assertIn(text, rendered)

    @unittest.skipIf(os.name == "nt", "需要 POSIX 伪终端")
    def test_interactive_followup_menu(self):
        def run_terminal(keys, *args, width=76):
            master, slave_fd = pty.openpty()  # type: ignore[attr-defined]
            slave: Optional[int] = slave_fd
            process = None
            chunks: list[bytes] = []
            deadline = time.monotonic() + 10
            try:
                try:
                    terminal_attributes = termios.tcgetattr(slave_fd)  # type: ignore[attr-defined]
                    terminal_attributes[3] &= ~getattr(termios, "ECHO")
                    termios.tcsetattr(  # type: ignore[attr-defined]
                        slave_fd, getattr(termios, "TCSANOW"), terminal_attributes
                    )
                    process = subprocess.Popen(
                        [sys.executable, "-B", str(ROOT / "main.py"), *args],
                        env=dict(self.env, TERM="xterm-256color", NO_COLOR="1", COLUMNS=str(width),
                                 LC_ALL="C", PYTHONUTF8="0", PYTHONIOENCODING="ascii"),
                        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                    )
                finally:
                    os.close(slave_fd)
                    slave = None
                if keys:
                    os.write(master, keys)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                        self.fail(f"Interactive CLI timed out: {b''.join(chunks).decode('utf-8', 'replace')}")
                    try:
                        chunk = os.read(master, 8192)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        break
                    if not chunk:
                        break
                    chunks.append(chunk)
                output = b"".join(chunks).decode("utf-8")
                self.assertEqual(process.wait(timeout=2), 0, output)
                return output
            finally:
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
                os.close(master)
                if slave is not None:
                    os.close(slave)

        output = run_terminal("1\n1\n2\n3\n清茶\n糕点\n\n".encode("utf-8"))
        self.assertLess(output.index("符卡："), output.index("详卦"))
        self.assertEqual(output.count("卦盘总览"), 2)
        self.assertIn("今日可行小事：", output)
        self.assertIn("随机择一", output)
        self.assertRegex(output, r"本座随机取：(?:清茶|糕点)。仅供娱乐")
        self.assertIn("仅供娱乐", output.split("本座随机取：", 1)[1])

        repeat = run_terminal(b"2\n\n")
        self.assertIn("同日诸元未变", repeat)
        self.assertIn("今日可行小事：", repeat)
        narrow = run_terminal("3\n茶\n糕\n\n".encode("utf-8"), width=12)
        self.assertRegex(narrow, r"第一项[^\r\n]*\r?\n返回）：")
        self.assertRegex(narrow, r"第二项[^\r\n]*\r?\n返回）：")
        choice = "清茶　👩🏽‍💻"
        self.assertIn(f"本座随机取：{choice}", run_terminal(
            f"3\n{choice}\n{choice}\n\n".encode("utf-8")))

        for args in (("--full",), ("--date", "2026-11-08"), ("--plain",)):
            with self.subTest(args=args):
                self.assertNotIn("随机择一", run_terminal(b"", *args))
        self.assertNotIn("随机择一", self.run_cli().stdout)

    @unittest.skipIf(os.name == "nt", "需要 POSIX 伪终端")
    def test_interactive_menu_adapts_to_terminal_resize(self):
        master, slave_fd = pty.openpty()  # type: ignore[attr-defined]
        slave: Optional[int] = slave_fd
        process = None
        buffer = bytearray()
        deadline = time.monotonic() + 10

        def read_until_prompt(offset: int) -> str:
            while True:
                if buffer[offset:].endswith(b"> "):
                    return buffer[offset:].decode("utf-8")
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                    self.fail(f"Interactive CLI timed out: {buffer.decode('utf-8', 'replace')}")
                chunk = os.read(master, 8192)
                if not chunk:
                    self.fail(f"Unexpected EOF: {buffer.decode('utf-8', 'replace')}")
                buffer.extend(chunk)

        try:
            try:
                terminal_attributes = termios.tcgetattr(slave_fd)  # type: ignore[attr-defined]
                terminal_attributes[3] &= ~getattr(termios, "ECHO")
                termios.tcsetattr(  # type: ignore[attr-defined]
                    slave_fd, getattr(termios, "TCSANOW"), terminal_attributes
                )
                fcntl.ioctl(  # type: ignore[attr-defined]
                    slave_fd,
                    getattr(termios, "TIOCSWINSZ"),
                    struct.pack("HHHH", 24, 76, 0, 0),
                )
                process = subprocess.Popen(
                    [sys.executable, "-B", str(ROOT / "main.py")],
                    env=dict(self.env, TERM="xterm-256color", NO_COLOR="1", COLUMNS="76",
                             LC_ALL="C", PYTHONUTF8="0", PYTHONIOENCODING="ascii"),
                    stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                )
            finally:
                os.close(slave_fd)
                slave = None

            first_screen = read_until_prompt(0)
            self.assertIn("符卡：", first_screen)
            after_first_prompt = len(buffer)

            fcntl.ioctl(  # type: ignore[attr-defined]
                master,
                getattr(termios, "TIOCSWINSZ"),
                struct.pack("HHHH", 24, 20, 0, 0),
            )
            os.write(master, b"1\n")
            resized_screen = read_until_prompt(after_first_prompt)
            self.assertIn("卦盘总览", resized_screen)
            self.assertTrue(
                all(display_width(line) <= 20 for line in resized_screen.splitlines()),
                resized_screen,
            )

            os.write(master, b"\n")
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
                    self.fail(f"Interactive CLI exit timed out: {buffer.decode('utf-8', 'replace')}")
                try:
                    chunk = os.read(master, 8192)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not chunk:
                    break
                buffer.extend(chunk)
            self.assertEqual(process.wait(timeout=2), 0)
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=2)
            os.close(master)
            if slave is not None:
                os.close(slave)

    @unittest.skipIf(os.name == "nt", "需要 POSIX 伪终端")
    def test_tty_ansi_emoji_and_no_color(self):
        for extra, colored in (
            ({}, True),
            ({"NO_COLOR": ""}, False),
            ({"NO_COLOR": "1"}, False),
            ({"TERM": "dumb"}, False),
        ):
            master, slave_fd = pty.openpty()  # type: ignore[attr-defined]
            slave: Optional[int] = slave_fd
            process = None
            try:
                try:
                    tty_env = dict(self.env, TERM="xterm-256color")
                    tty_env.pop("NO_COLOR", None)
                    tty_env.update(extra)
                    process = subprocess.Popen(
                        [sys.executable, "-I", "-B", str(ROOT / "main.py"),
                         "--full", "--date", "2026-11-08"],
                        env=tty_env, stdout=slave_fd, stderr=slave_fd,
                    )
                finally:
                    os.close(slave_fd)
                    slave = None
                chunks = []
                while True:
                    try:
                        chunk = os.read(master, 8192)
                    except OSError:
                        break
                    if not chunk:
                        break
                    chunks.append(chunk)
                self.assertEqual(process.wait(timeout=10), 0)
                output = b"".join(chunks).decode("utf-8")
                self.assertEqual("\x1b[" in output, colored)
                self.assertEqual("🔮" in output, extra.get("TERM") != "dumb")
            finally:
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
                os.close(master)
                if slave is not None:
                    os.close(slave)

    def test_zero_terminal_columns_use_readable_fallback(self):
        import contextlib
        import io

        from daily_fortune.cli import main

        with patch.dict(os.environ, self.env), \
                patch("shutil.get_terminal_size", return_value=os.terminal_size((0, 0))), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--date", "2026-11-08"]), 0)
        self.assertEqual(len(output.getvalue().splitlines()), 7)

    def test_offline_execution_with_network_functions_blocked(self):
        import contextlib
        import io

        from daily_fortune.cli import main
        with patch.dict(os.environ, self.env), patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                patch("socket.create_connection", side_effect=AssertionError("network forbidden")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["--plain"]), 0)
        self.assertIn("穷观阵推演已毕", output.getvalue())

    def test_identity_private_atomic_and_corruption_never_resets(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(lambda _: load_identity(self.state), range(30)))
        self.assertEqual(len(set(values)), 1)
        key = self.state / "user-id"
        if os.name != "nt":
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.state.iterdir()), [key])
        key.write_text("broken", encoding="utf-8")
        with self.assertRaises(IdentityError):
            load_identity(self.state)
        self.assertEqual(key.read_text(), "broken")
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)

    def test_identity_accepts_crlf_without_rewriting(self):
        self.state.mkdir(parents=True, mode=0o700)
        key = self.state / "user-id"
        original = (USER + "\r\n").encode("ascii")
        key.write_bytes(original)
        key.chmod(0o600)
        self.assertEqual(load_identity(self.state), USER)
        self.assertEqual(key.read_bytes(), original)

    def test_keyboard_interrupt_returns_130_without_traceback(self):
        from daily_fortune.cli import main

        with patch("daily_fortune.cli.state_directory", side_effect=KeyboardInterrupt), \
                patch.dict(os.environ, self.env):
            self.assertEqual(main(["--plain"]), 130)

    def test_old_draw_markers_are_bounded(self):
        self.state.mkdir(mode=0o700)
        today = date(2026, 11, 8)
        expired = today - timedelta(days=DRAW_HISTORY_DAYS)
        expired_marker = self.state / f"drawn-{expired.isoformat()}"
        expired_marker.write_bytes(b"1")
        old = today - timedelta(days=DRAW_HISTORY_DAYS + 1)
        old_marker = self.state / f"drawn-{old.isoformat()}"
        old_marker.write_bytes(b"1")
        recent = today - timedelta(days=DRAW_HISTORY_DAYS - 1)
        recent_marker = self.state / f"drawn-{recent.isoformat()}"
        recent_marker.write_bytes(b"1")
        unrelated = self.state / "drawn-not-a-date"
        unrelated.write_bytes(b"keep")

        with daily_draw(self.state, today):
            pass

        self.assertFalse(expired_marker.exists())
        self.assertFalse(old_marker.exists())
        self.assertTrue(recent_marker.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue((self.state / f"drawn-{today.isoformat()}").exists())

        exact_state = Path(self.temp.name) / "bounded-400"
        exact_state.mkdir(mode=0o700)
        for offset in range(1, DRAW_HISTORY_DAYS + 6):
            past = today - timedelta(days=offset)
            (exact_state / f"drawn-{past.isoformat()}").write_bytes(b"1")
        (exact_state / "drawn-note").write_bytes(b"keep")
        with daily_draw(exact_state, today):
            pass
        kept_days = sorted(
            p.name for p in exact_state.iterdir()
            if p.name.startswith("drawn-") and p.name != "drawn-note"
        )
        self.assertEqual(len(kept_days), DRAW_HISTORY_DAYS)
        self.assertEqual(kept_days[0], f"drawn-{recent.isoformat()}")
        self.assertEqual(kept_days[-1], f"drawn-{today.isoformat()}")
        self.assertTrue((exact_state / "drawn-note").exists())

    def test_old_draw_marker_cleanup_tolerates_concurrent_removal(self):
        self.state.mkdir(mode=0o700)
        today = date(2026, 11, 8)
        old_marker = self.state / (
            f"drawn-{(today - timedelta(days=DRAW_HISTORY_DAYS + 1)).isoformat()}"
        )
        old_marker.write_bytes(b"1")
        original_lstat = Path.lstat
        removed_by_other_process = False

        def racing_lstat(path):
            nonlocal removed_by_other_process
            info = original_lstat(path)
            if path == old_marker and not removed_by_other_process:
                old_marker.unlink()
                removed_by_other_process = True
            return info

        with patch.object(Path, "lstat", new=racing_lstat):
            with daily_draw(self.state, today):
                pass
        self.assertTrue(removed_by_other_process)
        self.assertFalse(old_marker.exists())

    def test_state_directory_rejects_relative_or_unresolvable_paths(self):
        for setting in ("relative-state", "~daily-fortune-user-that-does-not-exist/state"):
            with self.subTest(setting=setting):
                result = self.run_cli("--plain", DAILY_FORTUNE_HOME=setting)
                self.assertEqual(result.returncode, 1)
                expected_error = ("必须是绝对路径" if setting.startswith("relative")
                                  else "无法解析")
                self.assertIn(expected_error, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        with self.assertRaises(IdentityError):
            load_identity(Path("relative-state"))

    @unittest.skipIf(os.name == "nt", "需要 POSIX HOME 语义")
    def test_relative_home_is_rejected(self):
        with patch.dict(os.environ, {"HOME": "relative-home"}, clear=True):
            with self.assertRaises(IdentityError):
                state_directory()

    def test_state_directory_is_synced_when_files_are_published(self):
        with patch("daily_fortune.identity.sync_directory") as sync:
            load_identity(self.state)
            sync.assert_called_once_with(self.state)

        day = date(2026, 11, 8)
        with patch("daily_fortune.draw_memory.sync_directory") as sync:
            with daily_draw(self.state, day):
                pass
            sync.assert_called_once_with(self.state)

    @unittest.skipUnless(os.name == "nt", "需要 Windows 用户目录")
    def test_windows_state_directory(self):
        profile = Path(self.temp.name) / "用户"
        local = Path(self.temp.name) / "本地应用"
        with patch.dict(os.environ, USERPROFILE=str(profile), LOCALAPPDATA=str(local),
                        DAILY_FORTUNE_HOME=str(self.state)):
            self.assertEqual(state_directory(), self.state)
            del os.environ["DAILY_FORTUNE_HOME"]
            self.assertEqual(state_directory(), local / "daily-fortune" / "state")
            os.environ["LOCALAPPDATA"] = "relative"
            with self.assertRaises(IdentityError):
                state_directory()
            del os.environ["LOCALAPPDATA"]
            self.assertEqual(state_directory(), profile / "AppData" / "Local" / "daily-fortune" / "state")

    def test_symlink_state_errors(self):
        target = Path(self.temp.name) / "target"
        target.mkdir()
        try:
            self.state.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            if sys.platform == "win32" and exc.winerror == 1314:
                self.skipTest("Windows 当前用户无法创建符号链接")
            raise
        with self.assertRaises(IdentityError):
            load_identity(self.state)

    @unittest.skipIf(os.name == "nt", "需要 POSIX 目录权限")
    def test_unwritable_state_errors(self):
        self.state.mkdir(mode=0o500)
        try:
            with self.assertRaises(IdentityError):
                load_identity(self.state)
        finally:
            self.state.chmod(0o700)

    @unittest.skipIf(os.name == "nt", "需要 POSIX 目录权限")
    def test_existing_state_directory_permissions(self):
        private_state = Path(self.temp.name) / "state-700"
        private_state.mkdir(mode=0o700)
        private_state.chmod(0o700)
        ok_result = self.run_cli("--plain", DAILY_FORTUNE_HOME=str(private_state))
        self.assertEqual(ok_result.returncode, 0, ok_result.stderr)
        self.assertIn("符卡：", ok_result.stdout)

        wide_state = Path(self.temp.name) / "state 755"
        wide_state.mkdir(mode=0o755)
        wide_state.chmod(0o755)
        expected_hint = f"chmod 700 {shlex.quote(str(wide_state))}"
        with self.assertRaises(IdentityError) as id_err:
            load_identity(wide_state)
        self.assertIn(expected_hint, str(id_err.exception))
        with self.assertRaises(DrawMemoryError) as draw_err:
            with daily_draw(wide_state, DAY):
                pass
        self.assertIn(expected_hint, str(draw_err.exception))
        wide_result = self.run_cli("--plain", DAILY_FORTUNE_HOME=str(wide_state))
        self.assertEqual(wide_result.returncode, 1)
        self.assertIn(expected_hint, wide_result.stderr)
        self.assertNotIn("Traceback", wide_result.stderr)
        self.assertEqual(wide_state.stat().st_mode & 0o777, 0o755)
        self.assertEqual(list(wide_state.iterdir()), [])

        wide_state.chmod(0o700)
        fixed_result = self.run_cli("--plain", DAILY_FORTUNE_HOME=str(wide_state))
        self.assertEqual(fixed_result.returncode, 0, fixed_result.stderr)
        self.assertIn("符卡：", fixed_result.stdout)

    def test_state_files_reject_symlinks(self):
        self.state.mkdir(mode=0o700)
        target = Path(self.temp.name) / "target"
        target.write_bytes((USER + "\n").encode("ascii"))
        key = self.state / "user-id"
        try:
            key.symlink_to(target)
        except OSError as exc:
            if sys.platform == "win32" and exc.winerror == 1314:
                self.skipTest("Windows 当前用户无法创建符号链接")
            raise
        with self.assertRaises(IdentityError):
            load_identity(self.state)

        day = date(2026, 11, 8)
        (self.state / f"drawn-{day.isoformat()}").symlink_to(target)
        with self.assertRaises(DrawMemoryError), daily_draw(self.state, day):
            self.fail("state symlink was opened")
        self.assertEqual(target.read_bytes(), (USER + "\n").encode("ascii"))

    @unittest.skipIf(os.name == "nt", "需要 POSIX 文件权限")
    def test_unreadable_unrelated_module_does_not_block_help_or_version(self):
        app_copy = Path(self.temp.name) / "app-copy"
        app_copy.mkdir(mode=0o755)
        shutil.copy2(ROOT / "main.py", app_copy / "main.py")
        shutil.copytree(
            ROOT / "daily_fortune",
            app_copy / "daily_fortune",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        scratch = app_copy / "daily_fortune" / "local_scratch.py"
        scratch.write_text("# local scratch note\nVALUE = 1\n", encoding="utf-8")
        scratch.chmod(0o000)
        cli_mod = app_copy / "daily_fortune" / "cli.py"
        try:
            try:
                scratch.read_bytes()
            except PermissionError:
                pass
            else:
                self.skipTest("当前账号可读取 0000 文件，无法模拟不可读权限。")
            for args in (("--help",), ("--version",), ("--date", "2026-11-08", "--plain")):
                res = subprocess.run(
                    [sys.executable, "-I", "-B", str(app_copy / "main.py"), *args],
                    env=self.env,
                    capture_output=True,
                    encoding="utf-8",
                )
                self.assertEqual(res.returncode, 0, res.stderr)
            imp = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    (
                        "import runpy; "
                        f"runpy.run_path({str(app_copy / 'main.py')!r}, run_name='not_main'); "
                        "import daily_fortune.local_scratch"
                    ),
                ],
                env=self.env,
                capture_output=True,
                encoding="utf-8",
            )
            self.assertNotEqual(imp.returncode, 0)
            self.assertIn("PermissionError", imp.stderr)
            cli_mod.chmod(0o000)
            broken = subprocess.run(
                [sys.executable, "-I", "-B", str(app_copy / "main.py"), "--version"],
                env=self.env,
                capture_output=True,
                encoding="utf-8",
            )
            self.assertNotEqual(broken.returncode, 0)
            self.assertIn("PermissionError", broken.stderr)
        finally:
            cli_mod.chmod(0o644)
            scratch.chmod(0o644)


class LayoutTests(unittest.TestCase):
    def test_known_display_clusters(self):
        self.assertEqual(display_width("中文abc"), 7)
        self.assertEqual(display_width("\x1b[31m中文\x1b[0m"), 4)
        for text, expected in (("e\u0301", 1), ("🔮", 2), ("👩🏽‍💻", 2), ("🇨🇳", 2), ("1️⃣", 2)):
            self.assertEqual(len(list(clusters(text))), 1)
            self.assertEqual(display_width(text), expected)
        self.assertEqual(wrap("中文abc", 4), ["中文", "abc"])
        self.assertEqual(wrap("今天可以读书：读一页。", 12), ["今天可以读", "书：读一页。"])

    def test_windows_from_very_narrow_to_wide(self):
        report = generate(date(2026, 11, 8), USER)
        compact = summarize(date(2026, 11, 8), USER)
        for width in (2, 8, 12, 20, 31, 32, 40, 60, 80, 120):
            for plain in (False, True):
                results = (
                    render(report, width=width, color=True, emoji=True, plain=plain),
                    render_compact(compact, width=width, color=True, plain=plain),
                )
                for result in results:
                    self.assertTrue(
                        all(display_width(line) <= min(width, 78) for line in result.splitlines()),
                        (width, plain),
                    )
                if plain:
                    self.assertTrue(all("\x1b" not in result for result in results))


if __name__ == "__main__":
    unittest.main()
