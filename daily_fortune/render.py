"""A small column-aware renderer for our controlled Chinese content.

This is intentionally not a complete UAX #29 grapheme segmenter. It handles
combining marks, variation selectors, common emoji modifiers/ZWJ and flags;
no complex emoji are used in aligned report fields.
"""

import os
import re
import shutil
import sys
import unicodedata

from .content import LABELS

ANSI = re.compile(r"\x1b\[[0-9;]*m")
CLOSING_PUNCTUATION = frozenset("，。！？：；、）》】」』…,.!?;:%")
OPENING_PUNCTUATION = frozenset("（《【「『(")


def _extension(char):
    code = ord(char)
    return (unicodedata.category(char) in ("Mn", "Me") or
            0xFE00 <= code <= 0xFE0F or 0x1F3FB <= code <= 0x1F3FF)


def clusters(text):
    """Yield the display clusters needed by this program, never split a ZWJ."""
    current = ""
    for char in ANSI.sub("", text):
        regional = 0x1F1E6 <= ord(char) <= 0x1F1FF
        paired_flag = (regional and len(current) == 1 and
                       0x1F1E6 <= ord(current) <= 0x1F1FF)
        if current and (_extension(char) or char == "\u200d" or current.endswith("\u200d") or paired_flag):
            current += char
        else:
            if current:
                yield current
            current = char
    if current:
        yield current


def cluster_width(cluster):
    if "\ufe0f" in cluster or "\u20e3" in cluster or any(0x1F000 <= ord(c) <= 0x1FAFF for c in cluster):
        return 2
    return max((0 if _extension(c) or unicodedata.category(c) in ("Cc", "Cf")
                else 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
                for c in cluster), default=0)


def display_width(text):
    return sum(cluster_width(c) for c in clusters(text))


def terminal_width(fallback=76):
    """Query live TTY width first so window resizes override stale COLUMNS."""
    try:
        columns = os.get_terminal_size(sys.stdout.fileno()).columns
    except (AttributeError, OSError, ValueError):
        columns = 0
    if columns > 0:
        return columns
    return shutil.get_terminal_size(fallback=(fallback, 24)).columns or fallback


def wrap(text, width, indent=""):
    """Wrap by terminal cells. Used before SGR decoration is applied."""
    width = max(2, width)
    indent_width = display_width(indent)
    if indent_width >= width - 1:
        indent, indent_width = "", 0
    lines = []
    capacity = width - indent_width
    for paragraph in text.split("\n"):
        pending = list(clusters(paragraph))
        start = 0
        while start < len(pending):
            if pending[start] == " ":
                start += 1
                continue
            end, used = start, 0
            while end < len(pending):
                columns = cluster_width(pending[end])
                if used + columns > capacity:
                    break
                used += columns
                end += 1
            end = max(start + 1, end)
            # Basic Chinese line-breaking: avoid a closing mark at line start
            # or an opening mark at line end when there is room to move text.
            while end > start + 1 and (
                (end < len(pending) and pending[end] in CLOSING_PUNCTUATION)
                or pending[end - 1] in OPENING_PUNCTUATION
            ):
                end -= 1
            lines.append((indent + "".join(pending[start:end])).rstrip())
            start = end
        if not pending:
            lines.append("")
    return lines or [""]


def render_compact(report, width=76, color=False, plain=False):
    width = min(78, width)
    rows = [report.opening]
    rows.extend(f"{label}：{value}" for label, value in report.scores)
    rows.append(f"符卡：{report.card}")
    lines = [line for row in rows for line in wrap(row, width)]
    for line in wrap(f"点评：{report.comment}", width):
        lines.append(f"\x1b[1m{line}\x1b[0m" if color and not plain else line)
    stars = f"{report.stars}/7" if plain else "★" * report.stars + "☆" * (7 - report.stars)
    lines.extend(wrap(stars, width))
    return "\n".join(lines) + "\n"


def render(report, width=76, color=False, plain=False, emoji=False):
    width = max(2, min(78, width))
    color = color and not plain
    output = []

    def add(text="", style=None, indent=""):
        for line in wrap(text, width, indent):
            output.append(("\x1b[%sm%s\x1b[0m" % (style, line)) if color and style and line else line)

    def section(title):
        add()
        add("[%s]" % title if plain else "【%s】" % title, "1;36")

    title = "穷观阵启 · 本座推演今日卦势"
    if not plain:
        title = f"🔮 {title}" if emoji else f"✦ {title} ✦"
    add(title, "1;35")
    add("-" * width if plain else "─" * width, "2")
    weekday = "一二三四五六日"[report.day.weekday()]
    add("推演日期：%s  星期%s" % (report.day.isoformat(), weekday))
    add(f"主象线索：{report.theme} · {report.keyword}", "33")

    section("卦盘总览")
    label_width = max(display_width(LABELS[s.key]) for s in report.scores)
    for score in report.scores:
        label = LABELS[score.key]
        stars = "%d/5" % score.stars if plain else "★" * score.stars + "☆" * (5 - score.stars)
        if width >= 32:
            line = label + " " * (label_width - display_width(label) + 2) + stars
            add(line, "32" if score.stars >= 4 else "33" if score.stars <= 2 else None)
        else:
            add(label + "：" + stars)
        add(score.note, indent="  ")

    section("今日兆象")
    for label, value in (("幸运数字", report.number), ("幸运颜色", report.color),
                         ("幸运方位", report.direction), ("幸运关键词", report.keyword),
                         ("幸运物品", report.object)):
        add("%s：%s" % (label, value))

    section("赛博黄历")
    add("宜行", "1;32")
    for activity in report.suitable:
        add(f"- {activity.name}：{activity.reason}")
    add("暂忌", "1;33")
    for activity in report.avoid:
        add(f"- {activity.name}：{activity.reason}")

    section("卦签解读")
    add(f"卦断：{report.grade}", "1;35")
    add(f"签义：{report.meaning}")
    add("意象：%s" % report.image)
    add(report.poem, indent="  ")
    add(f"解签：{report.interpretation}")

    section("太卜寄语")
    add(report.message)
    add(report.weekday_note)
    add()
    add("仅供娱乐。分数与兆象不预测未来，现实信息始终优先。", "2")
    add("投资、医疗、法律及重大关系决定，请以专业意见和本人判断为准。", "2")
    return "\n".join(output) + "\n"
