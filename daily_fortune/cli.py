"""Command-line interface; help/version never create state."""

import argparse
from contextlib import nullcontext, suppress
from datetime import date
import errno
import os
import re
import stat
import sys
from typing import ContextManager

from . import __version__
from .compact import already_drawn, summarize
from .draw_memory import DrawMemoryError, daily_draw
from .engine import generate
from .followup import show_followups
from .identity import IdentityError, load_identity, state_directory
from .render import render, render_compact, terminal_width, wrap


class Parser(argparse.ArgumentParser):
    def error(self, message):
        try:
            self.print_usage(sys.stderr)
            self.exit(2, "今日运势：参数错误：%s\n使用 --help 查看帮助。\n" % message)
        except (OSError, UnicodeError) as exc:
            if _stream_pipe_closed(exc, sys.stderr):
                _silence_stream("stderr")
                raise SystemExit(2)
            raise

    def exit(self, status=0, message=None):
        # Help and version can leave stdout buffered when argparse exits.
        if sys.stdout is not None:
            sys.stdout.flush()
        if message:
            self._print_message(message, sys.stderr)
            sys.stderr.flush()
        raise SystemExit(status)


def parse_date(value):
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("日期应为有效的 YYYY-MM-DD，例如 2026-11-08。") from exc


def _stream_pipe_closed(error, stream):
    if isinstance(error, BrokenPipeError):
        return True
    if sys.platform == "win32" and isinstance(error, OSError) and error.errno == errno.EINVAL:
        # Older Windows Python can expose a closed pipe as EINVAL.
        try:
            return stat.S_ISFIFO(os.fstat(stream.fileno()).st_mode)
        except OSError:
            pass
    return False


def _silence_stream(name):
    stream = getattr(sys, name)
    try:
        fd = stream.fileno()
        replacement = os.open(os.devnull, os.O_WRONLY)
    except (AttributeError, OSError, ValueError):
        with suppress(OSError):
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115
        return
    try:
        os.dup2(replacement, fd)
    finally:
        os.close(replacement)


def _report_error(message, status):
    try:
        print(message, file=sys.stderr)
        sys.stderr.flush()
    except (OSError, UnicodeError) as exc:
        if not _stream_pipe_closed(exc, sys.stderr):
            raise
        _silence_stream("stderr")
    return status


def main(argv=None):
    # Python sets a standard stream to None when its descriptor is already closed.
    if sys.stderr is None:
        _silence_stream("stderr")
    # Apply to help/version and argument errors as well as the report body.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = Parser(prog="今日运势", description="每天生成一张原创中文娱乐卦签，抽签记录只保存在本机。",
                    epilog="每日次数按系统本地日期计算。终端直接运行时可在签后选择小菜单，按回车收阵。",
                    add_help=False)
    parser.add_argument("--help", "-h", action="help", help="显示帮助并退出")
    parser.add_argument("--version", action="version", version="今日运势 " + __version__, help="显示版本并退出")
    parser.add_argument("--plain", action="store_true", help="用数字显示星级，关闭 ANSI、Emoji 和签后菜单")
    parser.add_argument("--full", action="store_true", help="查看七项卦势、行止清单和太卜寄语")
    parser.add_argument("--date", type=parse_date, metavar="YYYY-MM-DD", help="查看指定日期的模拟运势")
    try:
        args = parser.parse_args(argv)
        if sys.stdout is None:
            return _report_error("今日运势：无法输出报告：标准输出已关闭。", 1)
        day = args.date or date.today()
        directory = state_directory()
        identity = load_identity(directory)
        tty = sys.stdout.isatty()
        emoji = tty and os.environ.get("TERM") != "dumb"
        color = emoji and not args.plain and "NO_COLOR" not in os.environ
        colors: ContextManager[bool] = nullcontext(color)
        if sys.platform == "win32" and color:
            from ._windows import virtual_terminal

            colors = virtual_terminal(sys.stdout)
        # An unconfigured terminal can still report zero columns.
        width = terminal_width()
        draw = nullcontext(True) if args.date or args.full else daily_draw(directory, day)
        with colors as color:
            with draw as first_draw:
                if not first_draw:
                    output = "\n".join(wrap(already_drawn(day, identity), min(78, width))) + "\n"
                elif args.full:
                    output = render(generate(day, identity), width, color=color, plain=args.plain, emoji=emoji)
                else:
                    output = render_compact(summarize(day, identity), width, color=color, plain=args.plain)
                sys.stdout.write(output)
                sys.stdout.flush()
            interactive = tty and sys.stdin is not None and sys.stdin.isatty()
            if interactive and not (args.date or args.full or args.plain):
                if hasattr(sys.stdin, "reconfigure"):
                    sys.stdin.reconfigure(encoding="utf-8", errors="surrogateescape")
                show_followups(day, identity, color=color, emoji=emoji)
        return 0
    except KeyboardInterrupt:
        return 130
    except (IdentityError, DrawMemoryError) as exc:
        return _report_error("今日运势：%s" % exc, 1)
    except (OSError, UnicodeError) as exc:
        if _stream_pipe_closed(exc, sys.stdout):
            # Prevent the interpreter's final stdout flush from emitting a traceback.
            _silence_stream("stdout")
            return 0
        if _stream_pipe_closed(exc, sys.stderr):
            _silence_stream("stderr")
            return 1
        return _report_error("今日运势：无法输出报告：%s" % exc, 1)
