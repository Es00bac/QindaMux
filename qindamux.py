#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""qindamux: a terminal menu for the tmux sessions on another machine.

Lists the sessions on a host over ssh, shows a live preview of each one, and
attaches, creates, renames or closes them. Detaching from a session returns
to the menu. Standard library only.
"""

from __future__ import annotations

import argparse
import math
import os
import queue
import re
import secrets
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import textwrap
import threading
import time
import tty
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache

__version__ = "0.1.0"

DEFAULT_HOST = "qinda"
SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh", "nu"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
LIVE_SECONDS = 4          # output this recent counts as "live"
PREVIEW_LIMIT = 8         # sessions previewed per poll
POLL_SECONDS = 1.0
SESSION_ID = re.compile(r"^\$\d+$")

# --------------------------------------------------------------------------
# Colour and style

BOLD, DIM, ITALIC, UNDER, REVERSE, STRIKE = 1, 2, 4, 8, 16, 32
TRUECOLOR = True


def rgb(text):
    return tuple(int(text[i:i + 2], 16) for i in (1, 3, 5))


def blend(a, b, t):
    """Mix colour a towards colour b; t=0 gives a, t=1 gives b."""
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


class Theme:
    base = rgb("#0b0e14")       # screen background
    panel = rgb("#11151d")      # panel fill
    raised = rgb("#1a212c")     # keycaps, dialogs
    select = rgb("#1c2838")     # selected row
    line = rgb("#2e3949")       # quiet borders
    line_hi = rgb("#46586f")    # focused borders
    text = rgb("#d9dfe9")
    bright = rgb("#ffffff")
    dim = rgb("#8b95a7")
    faint = rgb("#566072")
    accent = rgb("#4fd6be")     # teal
    accent2 = rgb("#8b8cf8")    # violet
    green = rgb("#7ee787")
    yellow = rgb("#f0c060")
    red = rgb("#ff7b86")
    shadow = rgb("#05070a")


def rgb_to_256(c):
    r, g, b = c
    if abs(r - g) < 10 and abs(g - b) < 10:
        if r < 8:
            return 16
        if r > 248:
            return 231
        return 232 + min(23, round((r - 8) / 10))
    q = lambda v: 0 if v < 48 else 1 if v < 115 else min(5, (v - 35) // 40)
    return 16 + 36 * q(r) + 6 * q(g) + q(b)


def _colour(c, base):
    if c is None:
        return str(base + 1)
    if isinstance(c, int):
        return f"{base};5;{c}"
    if TRUECOLOR:
        return f"{base};2;{c[0]};{c[1]};{c[2]}"
    return f"{base};5;{rgb_to_256(c)}"


@lru_cache(maxsize=8192)
def sgr(style):
    fg, bg, attrs = style
    parts = ["0"]
    for bit, code in ((BOLD, "1"), (DIM, "2"), (ITALIC, "3"), (UNDER, "4"),
                      (REVERSE, "7"), (STRIKE, "9")):
        if attrs & bit:
            parts.append(code)
    parts.append(_colour(fg, 38))
    parts.append(_colour(bg, 48))
    return "\x1b[" + ";".join(parts) + "m"


def S(fg, bg, attrs=0):
    return (fg, bg, attrs)


@lru_cache(maxsize=8192)
def dimmed(style):
    """The style used for whatever sits behind a dialog."""
    fg, bg, attrs = style
    fg = blend(fg, Theme.shadow, 0.62) if isinstance(fg, tuple) else Theme.line
    bg = blend(bg, Theme.shadow, 0.55) if isinstance(bg, tuple) else Theme.shadow
    return (fg, bg, attrs & ~(BOLD | UNDER))


# --------------------------------------------------------------------------
# Text measurement

@lru_cache(maxsize=65536)
def cwidth(ch):
    o = ord(ch)
    if o < 32 or 0x7F <= o < 0xA0:
        return 0
    if o < 0x300:
        return 1
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def twidth(text):
    return sum(cwidth(ch) for ch in text)


def fit(text, width, ellipsis="…"):
    """Trim text to a display width, marking the cut."""
    if width <= 0:
        return ""
    if twidth(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        w = cwidth(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + ellipsis


def fit_path(path, width):
    """Trim a path from the middle so both ends stay readable."""
    if twidth(path) <= width:
        return path
    parts = path.split("/")
    if len(parts) > 3:
        head = parts[0]
        tail = parts[1:]
        while len(tail) > 1:
            tail = tail[1:]
            cand = head + "/…/" + "/".join(tail)
            if twidth(cand) <= width:
                return cand
    return "…" + path[-(width - 1):] if width > 1 else "…"


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def pretty_path(path, home, links):
    """Show a remote path the way its owner would type it."""
    for target in sorted(links, key=len, reverse=True):
        if path == target or path.startswith(target + "/"):
            path = links[target] + path[len(target):]
            break
    if home and (path == home or path.startswith(home + "/")):
        path = "~" + path[len(home):]
    return path


# --------------------------------------------------------------------------
# Cell canvas

class Canvas:
    """A grid of styled cells. A wide character owns two cells; the second
    holds an empty string."""

    def __init__(self, w, h, style):
        self.w, self.h = w, h
        self.ch = [[" "] * w for _ in range(h)]
        self.st = [[style] * w for _ in range(h)]
        self.wide = [False] * h         # rows holding a double-width character

    def put(self, x, y, text, style, maxw=None):
        if not (0 <= y < self.h):
            return x
        limit = self.w if maxw is None else min(self.w, x + maxw)
        row_c, row_s = self.ch[y], self.st[y]
        for ch in text:
            w = cwidth(ch)
            if w == 0:
                if 0 < x <= self.w and row_c[x - 1]:
                    row_c[x - 1] += ch
                continue
            if x + w > limit:
                break
            if x >= 0:
                if row_c[x] == "" and x > 0:
                    row_c[x - 1] = " "
                row_c[x], row_s[x] = ch, style
                nxt = x + w
                if w == 2:
                    row_c[x + 1], row_s[x + 1] = "", style
                    self.wide[y] = True
                if nxt < self.w and row_c[nxt] == "":
                    row_c[nxt] = " "
            x += w
        return x

    def put_right(self, x_end, y, text, style):
        """Write text so that it ends just before column x_end."""
        self.put(x_end - twidth(text), y, text, style)

    def gradient(self, x, y, text, c1, c2, bg, attrs=0):
        n = max(1, len(text) - 1)
        for i, ch in enumerate(text):
            x = self.put(x, y, ch, S(blend(c1, c2, i / n), bg, attrs))
        return x

    def fill(self, x, y, w, h, style, ch=" "):
        x0, x1 = max(0, x), min(self.w, x + w)
        for yy in range(max(0, y), min(self.h, y + h)):
            for xx in range(x0, x1):
                self.ch[yy][xx] = ch
                self.st[yy][xx] = style

    def box(self, x, y, w, h, border, fill=None):
        if w < 2 or h < 2:
            return
        if fill is not None:
            self.fill(x + 1, y + 1, w - 2, h - 2, fill)
        self.put(x, y, "╭" + "─" * (w - 2) + "╮", border)
        self.put(x, y + h - 1, "╰" + "─" * (w - 2) + "╯", border)
        for yy in range(y + 1, y + h - 1):
            self.put(x, yy, "│", border)
            self.put(x + w - 1, yy, "│", border)

    def blit(self, x, y, rows, w, h):
        """Copy pre-parsed cell rows into a clipped rectangle."""
        for r in range(min(h, len(rows))):
            yy = y + r
            if not (0 <= yy < self.h):
                continue
            src = rows[r]
            n = min(w, len(src), self.w - x)
            row_c, row_s = self.ch[yy], self.st[yy]
            for i in range(n):
                row_c[x + i], row_s[x + i] = src[i]
            if "" in row_c:
                self.wide[yy] = True
            if n and n < len(src) and src[n][0] == "":
                row_c[x + n - 1] = " "      # wide character cut in half

    def dim_all(self):
        for row in self.st:
            for i, style in enumerate(row):
                row[i] = dimmed(style)

    def row_string(self, y):
        chars, styles = self.ch[y], self.st[y]
        if not self.wide[y]:            # common case: one write per run of a style
            out, start, last = [], 0, styles[0]
            for x in range(1, self.w):
                s = styles[x]
                if s is not last and s != last:
                    out.append(sgr(last))
                    out.append("".join(chars[start:x]))
                    start, last = x, s
            out.append(sgr(last))
            out.append("".join(chars[start:]))
            return "".join(out)
        out, last = [], None
        for x in range(self.w):
            c = chars[x]
            if c == "":
                continue
            s = styles[x]
            if s != last:
                out.append(sgr(s))
                last = s
            out.append(c)
            if x + 1 < self.w and chars[x + 1] == "":
                # Terminals disagree about wide characters; re-anchor after one.
                out.append(f"\x1b[{x + 3}G")
        return "".join(out)


# --------------------------------------------------------------------------
# Reading tmux capture output (text with SGR colour codes)

ACS = dict(zip("jklmnqtuvwx`afgo~", "┘┐┌└┼─├┤┴┬│◆▒°±⎺·"))


def _apply_sgr(params, st):
    i, n = 0, len(params)
    while i < n:
        p = params[i]
        i += 1
        if ":" in p:
            sub = p.split(":")
            code = int(sub[0] or 0) if sub[0].isdigit() or not sub[0] else -1
            if code in (38, 48):
                nums = [int(v) for v in sub[1:] if v.isdigit()]
                if len(sub) > 1 and sub[1] == "5" and len(nums) >= 2:
                    st[0 if code == 38 else 1] = nums[1]
                elif len(sub) > 1 and sub[1] == "2" and len(nums) >= 4:
                    st[0 if code == 38 else 1] = tuple(nums[-3:])
            elif code == 4:
                if len(sub) > 1 and sub[1] == "0":
                    st[2] &= ~UNDER
                else:
                    st[2] |= UNDER
            continue
        if p and not p.isdigit():
            continue
        code = int(p) if p else 0
        if code == 0:
            st[0], st[1], st[2] = None, None, 0
        elif code == 1:
            st[2] |= BOLD
        elif code == 2:
            st[2] |= DIM
        elif code == 3:
            st[2] |= ITALIC
        elif code in (4, 21):
            st[2] |= UNDER
        elif code == 7:
            st[2] |= REVERSE
        elif code == 9:
            st[2] |= STRIKE
        elif code == 22:
            st[2] &= ~(BOLD | DIM)
        elif code == 23:
            st[2] &= ~ITALIC
        elif code == 24:
            st[2] &= ~UNDER
        elif code == 27:
            st[2] &= ~REVERSE
        elif code == 29:
            st[2] &= ~STRIKE
        elif 30 <= code <= 37:
            st[0] = code - 30
        elif 90 <= code <= 97:
            st[0] = code - 90 + 8
        elif code == 39:
            st[0] = None
        elif 40 <= code <= 47:
            st[1] = code - 40
        elif 100 <= code <= 107:
            st[1] = code - 100 + 8
        elif code == 49:
            st[1] = None
        elif code in (38, 48):
            slot = 0 if code == 38 else 1
            if i < n and params[i] == "5" and i + 1 < n:
                if params[i + 1].isdigit():
                    st[slot] = int(params[i + 1])
                i += 2
            elif i < n and params[i] == "2" and i + 3 < n:
                try:
                    st[slot] = tuple(int(v or 0) for v in params[i + 1:i + 4])
                except ValueError:
                    pass
                i += 4


def parse_ansi(text, default_fg, default_bg):
    """Turn tmux `capture-pane -e` output into rows of (char, style) cells.

    Colour state carries across lines, as tmux only writes changes."""
    rows, row = [], []
    st = [None, None, 0]
    acs = False
    cache = {}

    def style():
        key = (st[0], st[1], st[2])
        s = cache.get(key)
        if s is None:
            fg = default_fg if st[0] is None else st[0]
            bg = default_bg if st[1] is None else st[1]
            attrs = st[2]
            if attrs & REVERSE:
                fg, bg = bg, fg
                attrs &= ~REVERSE
            s = cache[key] = (fg, bg, attrs)
        return s

    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\x1b":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt == "[":
                j = i + 2
                while j < n and not ("@" <= text[j] <= "~"):
                    j += 1
                if j < n and text[j] == "m":
                    _apply_sgr(text[i + 2:j].split(";"), st)
                i = j + 1
            elif nxt == "]":
                j = i + 2
                while j < n and text[j] != "\x07" and text[j:j + 2] != "\x1b\\":
                    j += 1
                i = j + (1 if j < n and text[j] == "\x07" else 2)
            elif nxt in "()":
                acs = text[i + 2:i + 3] == "0" if nxt == "(" else acs
                i += 3
            else:
                i += 2
            continue
        i += 1
        if ch == "\n":
            rows.append(row)
            row = []
        elif ch == "\x0e":
            acs = True
        elif ch == "\x0f":
            acs = False
        else:
            if acs:
                ch = ACS.get(ch, ch)
            w = cwidth(ch)
            if w == 0:
                if row and row[-1][0]:
                    row[-1] = (row[-1][0] + ch, row[-1][1])
                continue
            s = style()
            row.append((ch, s))
            if w == 2:
                row.append(("", s))
    if row:
        rows.append(row)
    return rows


# --------------------------------------------------------------------------
# Keyboard and mouse input

CSI_KEYS = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home",
            "F": "end", "Z": "shift-tab"}
TILDE_KEYS = {"1": "home", "7": "home", "4": "end", "8": "end", "3": "delete",
              "5": "pgup", "6": "pgdn", "15": "f5"}


class Input:
    """Turns raw terminal bytes into events:
    ("key", name), ("char", c), ("paste", text), ("mouse", button, x, y, down)."""

    def __init__(self):
        self.buf = b""
        self.pasting = False

    def feed(self, data):
        self.buf += data

    def pending(self):
        return bool(self.buf)

    def parse(self, flush=False):
        ev, b = [], self.buf
        i, n = 0, len(b)
        while i < n:
            if self.pasting:
                end = b.find(b"\x1b[201~", i)
                if end < 0 and not flush:
                    break
                stop = n if end < 0 else end
                ev.append(("paste", b[i:stop].decode("utf-8", "replace")))
                i = n if end < 0 else end + 6
                self.pasting = False
                continue
            c = b[i]
            if c == 0x1B:
                if i + 1 >= n:
                    if flush:
                        ev.append(("key", "esc"))
                        i += 1
                    break
                d = b[i + 1]
                if d == 0x5B:                       # CSI
                    j = i + 2
                    while j < n and not (0x40 <= b[j] <= 0x7E):
                        j += 1
                    if j >= n:
                        if flush:
                            i = n
                        break
                    if j == i + 2 and b[j] == 0x4D:  # old-style mouse report: 3 raw bytes
                        if j + 3 >= n and not flush:
                            break
                        i = min(n, j + 4)
                        continue
                    ev.extend(self._csi(b[i + 2:j].decode("ascii", "replace"), chr(b[j])))
                    i = j + 1
                elif d == 0x4F:                     # SS3
                    if i + 2 >= n:
                        if flush:
                            i = n
                        break
                    name = CSI_KEYS.get(chr(b[i + 2]))
                    if name:
                        ev.append(("key", name))
                    i += 3
                elif d == 0x1B:
                    ev.append(("key", "esc"))
                    i += 1
                else:                               # Alt+key: swallow both
                    i += 1 + self._utf8_len(d)
                continue
            if c < 0x20 or c == 0x7F:
                name = {0x0D: "enter", 0x0A: "enter", 0x09: "tab", 0x7F: "backspace",
                        0x08: "backspace"}.get(c)
                if name is None and 1 <= c <= 26:
                    name = "ctrl-" + chr(c + 96)
                if name:
                    ev.append(("key", name))
                i += 1
                continue
            size = self._utf8_len(c)
            if i + size > n:
                if flush:
                    i = n
                break
            ev.append(("char", b[i:i + size].decode("utf-8", "replace")))
            i += size
        self.buf = b[i:]
        return ev

    @staticmethod
    def _utf8_len(lead):
        return 1 if lead < 0xC0 else 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4

    def _csi(self, params, final):
        if params.startswith("<") and final in "Mm":
            try:
                button, x, y = (int(v) for v in params[1:].split(";"))
            except ValueError:
                return []
            return [("mouse", button, x - 1, y - 1, final == "M")]
        if final == "~":
            num = params.split(";")[0]
            if num == "200":
                self.pasting = True
                return []
            name = TILDE_KEYS.get(num)
            return [("key", name)] if name else []
        name = CSI_KEYS.get(final)
        return [("key", name)] if name else []


class Field:
    """A one-line text box."""

    def __init__(self, text=""):
        self.text = text
        self.cursor = len(text)

    def set(self, text):
        self.text = text
        self.cursor = len(text)

    def insert(self, text):
        text = "".join(ch for ch in text if ch >= " " and ch != "\x7f")
        self.text = self.text[:self.cursor] + text + self.text[self.cursor:]
        self.cursor += len(text)

    def key(self, name):
        """Apply an editing key. Returns True when the key was used."""
        t, c = self.text, self.cursor
        if name == "backspace":
            if c:
                self.text, self.cursor = t[:c - 1] + t[c:], c - 1
        elif name == "delete":
            self.text = t[:c] + t[c + 1:]
        elif name == "left":
            self.cursor = max(0, c - 1)
        elif name == "right":
            self.cursor = min(len(t), c + 1)
        elif name in ("home", "ctrl-a"):
            self.cursor = 0
        elif name in ("end", "ctrl-e"):
            self.cursor = len(t)
        elif name == "ctrl-u":
            self.text, self.cursor = t[c:], 0
        elif name == "ctrl-k":
            self.text = t[:c]
        elif name == "ctrl-w":
            j = c
            while j and t[j - 1] in " /":
                j -= 1
            while j and t[j - 1] not in " /":
                j -= 1
            self.text, self.cursor = t[:j] + t[c:], j
        else:
            return False
        return True


# --------------------------------------------------------------------------
# Talking to tmux on the other machine

@dataclass
class Window:
    index: str
    name: str
    active: bool
    panes: int
    flags: str
    activity: float
    command: str


@dataclass
class Session:
    id: str
    name: str
    windows: int
    attached: int
    created: float
    activity: float
    alerts: str
    command: str
    path: str
    title: str
    wins: list = field(default_factory=list)

    @property
    def last_output(self):
        return max([w.activity for w in self.wins] or [self.activity])


@dataclass
class Preview:
    rows: list
    width: int
    height: int
    cursor_y: int


@dataclass
class Snapshot:
    ok: bool = True
    error: str = ""
    note: str = ""
    now: float = 0.0
    home: str = ""
    host: str = ""
    prefix: str = ""
    sessions: list = field(default_factory=list)
    previews: dict = field(default_factory=dict)
    links: dict | None = None
    latency: float = 0.0
    taken: float = 0.0


SESSION_FORMAT = "\t".join("#{%s}" % f for f in (
    "session_id", "session_name", "session_windows", "session_attached",
    "session_created", "session_activity", "session_alerts",
    "pane_current_command", "pane_current_path", "pane_title"))
WINDOW_FORMAT = "\t".join("#{%s}" % f for f in (
    "session_id", "window_index", "window_name", "window_active", "window_panes",
    "window_flags", "window_activity", "pane_current_command"))


# Folders in the home directory that are really somewhere else (symlinks and
# bind mounts), so paths can be shown the way their owner types them.
LINKS_SCRIPT = r"""echo "$M links"
for l in "$HOME"/*; do
  if [ -L "$l" ] && [ -d "$l" ]; then
    printf '%s link %s\t%s\n' "$M" "$l" "$(readlink -f "$l")"
  fi
done
if command -v findmnt >/dev/null 2>&1; then
  findmnt -rn -o TARGET,SOURCE,FSROOT 2>/dev/null | awk -v h="$HOME/" -v m="$M" '
    { dev = $2; sub(/\[.*$/, "", dev); t[NR] = $1; d[NR] = dev; r[NR] = $3 }
    END {
      for (i = 1; i <= NR; i++) if (index(t[i], h) == 1 && r[i] != "/")
        for (j = 1; j <= NR; j++) if (d[j] == d[i] && r[j] == "/") {
          printf "%s link %s\t%s%s\n", m, t[i], t[j], r[i]; break
        }
    }'
fi
"""


def _num(text, default=0.0):
    try:
        return float(text)
    except ValueError:
        return default


def parse_snapshot(out, marker):
    snap = Snapshot()
    by_id, section, pv, buf, ended = {}, None, None, [], False

    def close_preview():
        nonlocal pv
        if pv is not None:
            sid, w, h, cy = pv
            rows = parse_ansi("\n".join(buf), Theme.text, Theme.panel)
            snap.previews[sid] = Preview(rows, w, h, cy)
            pv = None

    lead = marker + " "
    for line in out.split("\n"):
        if line.startswith(lead):
            close_preview()
            tag, _, rest = line[len(lead):].partition(" ")
            section = tag
            if tag == "time":
                snap.now = _num(rest)
            elif tag == "home":
                snap.home = rest
            elif tag == "host":
                snap.host = rest
            elif tag == "prefix":
                snap.prefix = rest
            elif tag == "links":
                snap.links = {}
            elif tag == "link":
                link, _, target = rest.partition("\t")
                if snap.links is not None and target and target != link:
                    snap.links[target] = link
            elif tag == "preview":
                parts = rest.split()
                if parts and SESSION_ID.match(parts[0]):
                    nums = [int(_num(v)) for v in parts[1:4]] + [0, 0, 0]
                    pv, buf = (parts[0], nums[0], nums[1], nums[2]), []
            elif tag == "end":
                ended = True
            continue
        if section == "sessions":
            f = line.split("\t")
            if len(f) == 10 and SESSION_ID.match(f[0]):
                s = Session(f[0], f[1], int(_num(f[2])), int(_num(f[3])), _num(f[4]),
                            _num(f[5]), f[6], f[7], f[8], f[9])
                by_id[s.id] = s
                snap.sessions.append(s)
        elif section == "windows":
            f = line.split("\t")
            if len(f) == 8 and f[0] in by_id:
                by_id[f[0]].wins.append(Window(f[1], f[2], f[3] == "1", int(_num(f[4])),
                                               f[5], _num(f[6]), f[7]))
        elif section == "preview" and pv is not None:
            buf.append(line)
        elif section == "empty" and line.strip():
            snap.note = line.strip()
    close_preview()
    if not ended:
        snap.ok = False
        snap.error = "incomplete reply from tmux"
    return snap


class Remote:
    """Runs tmux on the target machine, over one shared ssh connection."""

    def __init__(self, host, local=False, socket_name=None):
        self.host = host
        self.local = local
        self.socket_name = socket_name
        self.label = socket.gethostname().split(".")[0] if local else host
        self.control = None
        if not local:
            runtime = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
            if os.access(runtime, os.W_OK):
                self.control = os.path.join(runtime, f"qindamux-{os.getpid()}.ctl")

    @property
    def tmux(self):
        return "tmux" + (f" -L {shlex.quote(self.socket_name)}" if self.socket_name else "")

    def _ssh(self, *extra):
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
                "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"]
        if self.control:
            argv += ["-o", "ControlMaster=auto", "-o", f"ControlPath={self.control}",
                     "-o", "ControlPersist=45"]
        return argv + list(extra) + [self.host]

    def script(self, text, timeout=12):
        """Run a POSIX shell script on the target. Returns (code, out, err)."""
        argv = ["sh", "-s"] if self.local else self._ssh() + ["sh -s"]
        # stderr goes to a file, not a pipe: a backgrounded ssh master that
        # kept a pipe open would stall the read.
        with tempfile.TemporaryFile() as errf:
            try:
                p = subprocess.run(argv, input=text.encode(), stdout=subprocess.PIPE,
                                   stderr=errf, timeout=timeout)
            except subprocess.TimeoutExpired:
                # Usually a shared connection that died while the laptop slept.
                # Drop it so the next attempt connects afresh.
                self.close()
                return 124, "", f"{self.label} did not answer in time"
            except OSError as e:
                return 127, "", str(e)
            errf.seek(0)
            err = errf.read().decode("utf-8", "replace").strip()
        return p.returncode, p.stdout.decode("utf-8", "replace"), err

    def attach_argv(self, target, create=False):
        """Command that puts the user inside a session."""
        if create:
            cmd = f"{self.tmux} new-session -A -s {shlex.quote(target)}"
        elif self.local and os.environ.get("TMUX") and not self.socket_name:
            cmd = f"{self.tmux} switch-client -t {shlex.quote(target)}"
        else:
            cmd = f"{self.tmux} attach-session -t {shlex.quote(target)}"
        if self.local:
            # Another tmux server (-L) may be entered from inside this one.
            return ["sh", "-c", ("unset TMUX; " if self.socket_name else "") + cmd]
        return self._ssh("-q", "-t") + [cmd]

    def close(self):
        if self.control and os.path.exists(self.control):
            try:
                subprocess.run(["ssh", "-o", f"ControlPath={self.control}", "-O", "exit",
                                self.host], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass

    # -- queries ---------------------------------------------------------

    def snapshot(self, preview_ids=(), want_links=False):
        marker = "@@" + secrets.token_hex(6)
        ids = " ".join(shlex.quote(i) for i in preview_ids if SESSION_ID.match(i))
        links = LINKS_SCRIPT if want_links else ""
        text = f"""M={shlex.quote(marker)}
T() {{ {self.tmux} "$@"; }}
echo "$M time $(date +%s)"
echo "$M home $HOME"
echo "$M host $(hostname)"
{links}if S=$(T list-sessions -F {shlex.quote(SESSION_FORMAT)} 2>&1); then
  echo "$M sessions"
  printf '%s\\n' "$S"
  echo "$M windows"
  T list-windows -a -F {shlex.quote(WINDOW_FORMAT)} 2>/dev/null
  echo "$M prefix $(T show-options -gv prefix 2>/dev/null)"
  for id in {ids}; do
    echo "$M preview $id $(T display-message -p -t "$id:" '#{{pane_width}} #{{pane_height}} #{{cursor_y}}' 2>/dev/null)"
    T capture-pane -p -e -N -t "$id:" 2>/dev/null
  done
else
  echo "$M empty"
  printf '%s\\n' "$S"
fi
echo "$M end"
"""
        t0 = time.monotonic()
        code, out, err = self.script(text)
        if marker + " end" not in out:
            msg = (err.splitlines() or ["no reply"])[-1]
            return Snapshot(ok=False, error=msg)
        snap = parse_snapshot(out, marker)
        snap.latency = time.monotonic() - t0
        snap.taken = time.monotonic()
        return snap

    # -- actions ---------------------------------------------------------

    @staticmethod
    def _dir_expr(path):
        """Shell words for a folder the user typed, honouring a leading ~."""
        path = path.strip() or "~"
        if path == "~":
            return '"$HOME"'
        if path.startswith("~/"):
            return '"$HOME"' + shlex.quote(path[1:])
        return shlex.quote(path)

    def _act(self, text):
        code, out, err = self.script(text)
        out = out.strip()
        if code != 0:
            return False, (out or err or f"failed ({code})").splitlines()[-1]
        return True, out

    def create(self, name, folder):
        return self._act(
            f"cd -- {self._dir_expr(folder)} 2>/dev/null || "
            f"{{ echo 'That folder does not exist on {self.label}'; exit 3; }}\n"
            f"{self.tmux} new-session -d -P -F '#{{session_id}}' -s {shlex.quote(name)} "
            f'-c "$PWD" 2>&1\n')

    def rename(self, sid, name):
        return self._act(f"{self.tmux} rename-session -t {shlex.quote(sid)} -- "
                         f"{shlex.quote(name)} 2>&1\n")

    def kill(self, sid):
        return self._act(f"{self.tmux} kill-session -t {shlex.quote(sid)} 2>&1\n")

    def complete_dir(self, prefix):
        """Folders on the target that start with what the user typed."""
        code, out, _ = self.script(
            f"for d in {self._dir_expr(prefix)}*/; do "
            f'[ -d "$d" ] && printf \'%s\\n\' "$d"; done 2>/dev/null | head -n 60\n',
            timeout=8)
        return [line for line in out.split("\n") if line]


class Poller(threading.Thread):
    """Fetches snapshots in the background so the menu never blocks on ssh."""

    def __init__(self, remote, wake):
        super().__init__(daemon=True)
        self.remote = remote
        self.wake = wake
        self.results = queue.Queue()
        self.kick = threading.Event()
        self.running = threading.Event()
        self.running.set()
        self.stopped = False
        self.targets = ()
        self.have_links = False

    def run(self):
        while not self.stopped:
            self.running.wait()
            self.kick.clear()
            try:
                snap = self.remote.snapshot(self.targets, want_links=not self.have_links)
            except Exception as e:                  # report it instead of going silent
                snap = Snapshot(ok=False, error=f"{type(e).__name__}: {e}")
            if snap.ok and snap.links is not None:
                self.have_links = True
            if self.stopped:
                break
            if self.running.is_set():
                self.results.put(snap)
                self.wake()
            self.kick.wait(POLL_SECONDS if snap.ok else 2.5)

    def refresh(self):
        self.kick.set()

    def pause(self):
        self.running.clear()

    def resume(self):
        self.running.set()
        self.kick.set()


# --------------------------------------------------------------------------
# The terminal itself

class Terminal:
    def __init__(self, mouse=True):
        self.fd_in = sys.stdin.fileno()
        self.fd_out = sys.stdout.fileno()
        self.mouse = mouse
        self.saved = None
        self.active = False
        self.prev = None
        self.prev_size = None

    def enter(self):
        self.saved = termios.tcgetattr(self.fd_in)
        tty.setraw(self.fd_in, termios.TCSADRAIN)
        self.write("\x1b[?1049h\x1b[?25l\x1b[?2004h"
                   + ("\x1b[?1000h\x1b[?1006h" if self.mouse else "") + "\x1b[2J")
        self.active = True
        self.prev = None

    def leave(self):
        if not self.active:
            return
        self.active = False
        self.write(("\x1b[?1006l\x1b[?1000l" if self.mouse else "")
                   + "\x1b[?2004l\x1b[0m\x1b[?25h\x1b[?1049l")
        termios.tcsetattr(self.fd_in, termios.TCSADRAIN, self.saved)

    def size(self):
        try:
            s = os.get_terminal_size(self.fd_out)
            return s.columns, s.lines
        except OSError:
            return 80, 24

    def write(self, data):
        b = data.encode("utf-8", "replace")
        while b:
            b = b[os.write(self.fd_out, b):]

    def present(self, cv):
        """Send only the rows that changed since the last frame."""
        rows = [cv.row_string(y) for y in range(cv.h)]
        full = self.prev is None or self.prev_size != (cv.w, cv.h)
        out = []
        for y, r in enumerate(rows):
            if full or self.prev[y] != r:
                out.append(f"\x1b[{y + 1};1H{r}\x1b[0m")
        if out:
            self.write("\x1b[?2026h" + "".join(out) + "\x1b[?2026l")
        self.prev, self.prev_size = rows, (cv.w, cv.h)


# --------------------------------------------------------------------------
# The menu

HELP = [
    ("↑ ↓  j k", "move through the sessions"),
    ("enter", "attach to the selected session"),
    ("1 … 9", "attach to a session by its number"),
    ("n", "create a new session"),
    ("r", "rename the selected session"),
    ("x", "close the selected session"),
    ("/", "filter by name, program or folder"),
    ("tab", "zoom the preview to the whole window"),
    ("R", "refresh now"),
    ("q", "quit"),
]


@lru_cache(maxsize=4)
def rule_styles(w):
    """The header underline: teal to violet, fading out to the right."""
    out = []
    for i in range(w):
        f = i / max(1, w - 1)
        colour = blend(blend(Theme.accent, Theme.accent2, min(1.0, f * 1.6)),
                       Theme.base, max(0.0, f * 1.25 - 0.25))
        out.append(S(colour, Theme.base))
    return out


class App:
    def __init__(self, remote, term, once=False):
        self.remote = remote
        self.term = term
        self.once = once
        self.input = Input()
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_w, False)
        self.poller = Poller(remote, self.wake)
        self.status = "connecting"
        self.error = ""
        self.note = ""
        self.sessions = []
        self.previews = {}
        self.links = {}
        self.home = ""
        self.prefix = "C-b"
        self.latency = 0.0
        self.clock = (0.0, time.monotonic())    # (their time, our monotonic time)
        self.sel_id = None
        self.want_id = None                     # select this once it shows up
        self.sel_index = 0
        self.scroll = 0
        self.mode = "list"
        self.zoom = False                       # preview fills the window
        self.filter = Field()
        self.form = None
        self.confirm = None
        self.toast = None
        self.hits = []
        self.last_click = (None, 0.0)
        self.quit = False
        self.started = time.monotonic()

    def wake(self, *_):
        try:
            os.write(self.wake_w, b"x")
        except OSError:
            pass

    # -- state -----------------------------------------------------------

    def now(self):
        return self.clock[0] + (time.monotonic() - self.clock[1])

    def view(self):
        q = self.filter.text.lower().strip()
        if not q:
            return self.sessions
        return [s for s in self.sessions
                if q in " ".join((s.name, s.title, s.command, s.path)).lower()]

    def selected(self):
        view = self.view()
        for s in view:
            if s.id == self.sel_id:
                return s
        return None

    def select_index(self, index):
        view = self.view()
        if not view:
            self.sel_id = None
            return
        self.sel_index = max(0, min(len(view) - 1, index))
        if view[self.sel_index].id != self.sel_id:
            self.sel_id = view[self.sel_index].id
            self.retarget()

    def reselect(self):
        """Keep the selection sensible after the list changed."""
        view = self.view()
        ids = [s.id for s in view]
        if self.want_id in ids:
            self.sel_id, self.want_id = self.want_id, None
        if self.sel_id in ids:
            self.sel_index = ids.index(self.sel_id)
        else:
            self.sel_id = None
            self.select_index(self.sel_index)
        self.retarget()

    def retarget(self):
        """Tell the poller which sessions to preview, selected one first."""
        ids = [s.id for s in self.view()]
        if self.sel_id in ids:
            i = ids.index(self.sel_id)
            ids = sorted(ids, key=lambda sid: abs(ids.index(sid) - i))
        targets = tuple(ids[:PREVIEW_LIMIT])
        if targets != self.poller.targets:
            self.poller.targets = targets
            if self.sel_id and self.sel_id not in self.previews:
                self.poller.refresh()

    def say(self, text, kind="info", seconds=4.0):
        self.toast = (text, kind, time.monotonic() + seconds)

    def on_snapshot(self, snap):
        if not snap.ok:
            self.status = "offline"
            self.error = snap.error
            return
        self.status = "ok"
        self.error = ""
        self.note = snap.note
        self.sessions = snap.sessions
        self.home = snap.home or self.home
        self.prefix = snap.prefix or self.prefix
        self.latency = snap.latency
        self.clock = (snap.now, snap.taken)
        if snap.links is not None:
            self.links = snap.links
        alive = {s.id for s in snap.sessions}
        self.previews.update(snap.previews)
        for sid in list(self.previews):
            if sid not in alive:
                del self.previews[sid]
        self.reselect()

    def path_of(self, s):
        return pretty_path(s.path, self.home, self.links)

    def is_live(self, s):
        return self.now() - s.last_output <= LIVE_SECONDS

    # -- actions ---------------------------------------------------------

    def attach(self, target, name, create=False):
        self.poller.pause()
        self.term.leave()
        detach = self.prefix.replace("C-", "Ctrl-")
        sys.stdout.write(f"\x1b[2mqindamux: opening '{name}' on {self.remote.label} "
                         f"(detach with {detach} then d to come back)\x1b[0m\n")
        sys.stdout.flush()
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            code = subprocess.call(self.remote.attach_argv(target, create))
        except OSError as e:
            code = 127
            self.say(str(e), "error", 6)
        finally:
            signal.signal(signal.SIGINT, old)
        if self.once:
            self.quit = True
            return
        while not self.poller.results.empty():      # answers from before we left
            self.poller.results.get_nowait()
        self.term.enter()
        self.poller.resume()
        if code == 255:
            self.say(f"Lost the connection to {self.remote.label}", "error", 6)
        elif code not in (0, 127):
            self.say(f"'{name}' is no longer there", "error", 5)

    def attach_selected(self):
        s = self.selected()
        if s:
            self.attach(s.id, s.name)

    def open_new(self):
        folders = []
        for s in self.sessions:
            p = self.path_of(s)
            if p and p not in folders:
                folders.append(p)
        self.form = {"kind": "new", "name": Field(), "dir": Field("~"), "focus": 0,
                     "error": "", "cands": folders[:6], "cand_i": -1, "hint": "recent"}
        self.mode = "form"

    def open_rename(self):
        s = self.selected()
        if s:
            self.form = {"kind": "rename", "sid": s.id, "old": s.name, "name": Field(s.name),
                         "focus": 0, "error": ""}
            self.mode = "form"

    def open_close(self):
        s = self.selected()
        if s:
            self.confirm = {"sid": s.id, "name": s.name, "focus": 0,
                            "command": s.command, "attached": s.attached,
                            "windows": s.windows}
            self.mode = "confirm"

    def submit_form(self):
        f = self.form
        name = f["name"].text.strip().replace(".", "_").replace(":", "_")
        if not name:
            f["error"] = "Give the session a name"
            f["focus"] = 0
            return
        if f["kind"] == "rename":
            if name == f["old"]:
                self.mode = "list"
                return
            ok, msg = self.remote.rename(f["sid"], name)
            if not ok:
                f["error"] = self.friendly(msg)
                return
            self.mode = "list"
            self.say(f"Renamed '{f['old']}' to '{name}'", "ok")
            self.poller.refresh()
            return
        if any(s.name == name for s in self.sessions):
            f["error"] = f"'{name}' already exists"
            f["focus"] = 0
            return
        ok, msg = self.remote.create(name, f["dir"].text)
        if not ok or not SESSION_ID.match(msg):
            f["error"] = self.friendly(msg)
            if "folder" in msg:
                f["focus"] = 1
            return
        self.mode = "list"
        self.filter.set("")
        self.want_id = msg
        self.attach(msg, name)

    @staticmethod
    def friendly(msg):
        if msg.startswith("duplicate session"):
            return "A session with that name already exists"
        return msg[:1].upper() + msg[1:] if msg else "That did not work"

    def do_close(self):
        c = self.confirm
        ok, msg = self.remote.kill(c["sid"])
        self.mode = "list"
        if ok:
            self.say(f"Closed '{c['name']}'", "ok")
            self.sessions = [s for s in self.sessions if s.id != c["sid"]]
            self.reselect()
        else:
            self.say(self.friendly(msg), "error", 6)
        self.poller.refresh()

    def complete_dir(self, step=1):
        f = self.form
        field_ = f["dir"]
        cands = f["cands"]
        if cands:                       # editing the box clears them, so these still apply
            if f["cand_i"] < 0:
                f["cand_i"] = 0 if step > 0 else len(cands) - 1
            else:
                f["cand_i"] = (f["cand_i"] + step) % len(cands)
            field_.set(cands[f["cand_i"]])
            return
        found = [pretty_path(p, self.home, {}) for p in self.remote.complete_dir(field_.text)]
        f["hint"] = "match"
        if not found:
            f["cands"], f["cand_i"] = [], -1
            f["error"] = "No folder starts with that"
            return
        f["error"] = ""
        if len(found) == 1:
            field_.set(found[0])
            f["cands"], f["cand_i"] = [], -1
            return
        common = os.path.commonprefix(found)
        if len(common) > len(field_.text):
            field_.set(common)
        f["cands"], f["cand_i"] = found, -1

    # -- input -----------------------------------------------------------

    def handle(self, ev):
        kind = ev[0]
        if kind == "mouse":
            return self.on_mouse(*ev[1:])
        if self.mode == "list":
            self.key_list(ev)
        elif self.mode == "filter":
            self.key_filter(ev)
        elif self.mode == "form":
            self.key_form(ev)
        elif self.mode == "confirm":
            self.key_confirm(ev)
        elif self.mode == "help":
            self.mode = "list"

    def move(self, delta):
        self.select_index(self.sel_index + delta)

    def key_nav(self, name):
        page = max(1, getattr(self, "page", 5))
        if name == "up":
            self.move(-1)
        elif name == "down":
            self.move(1)
        elif name == "pgup":
            self.move(-page)
        elif name == "pgdn":
            self.move(page)
        elif name == "home":
            self.select_index(0)
        elif name == "end":
            self.select_index(len(self.view()) - 1)
        else:
            return False
        return True

    def key_list(self, ev):
        kind, val = ev[0], ev[1]
        if kind == "key":
            if self.key_nav(val):
                return
            if val in ("enter", "right"):
                self.attach_selected()
            elif val == "tab":
                self.zoom = not self.zoom
            elif val == "esc":
                if self.zoom:
                    self.zoom = False
                elif self.filter.text:
                    self.filter.set("")
                    self.reselect()
                else:
                    self.quit = True
            elif val in ("ctrl-c", "ctrl-d"):
                self.quit = True
            elif val == "delete":
                self.open_close()
            elif val in ("ctrl-l", "f5"):
                self.term.prev = None
                self.poller.refresh()
        elif kind == "char":
            if val == "q":
                self.quit = True
            elif val == "j":
                self.move(1)
            elif val == "k":
                self.move(-1)
            elif val == "g":
                self.select_index(0)
            elif val == "G":
                self.select_index(len(self.view()) - 1)
            elif val == "l":
                self.attach_selected()
            elif val in ("n", "c"):
                self.open_new()
            elif val == "r":
                self.open_rename()
            elif val == "x":
                self.open_close()
            elif val == "/":
                self.mode = "filter"
            elif val in (" ", "z"):
                self.zoom = not self.zoom
            elif val == "?":
                self.mode = "help"
            elif val == "R":
                self.poller.refresh()
                self.say("Refreshed", "info", 1.5)
            elif val.isdigit() and val != "0":
                view = self.view()
                if int(val) <= len(view):
                    self.select_index(int(val) - 1)
                    self.attach_selected()

    def key_filter(self, ev):
        kind, val = ev[0], ev[1]
        if kind == "key":
            if val in ("up", "down", "pgup", "pgdn"):
                self.key_nav(val)
            elif val == "enter":
                self.mode = "list"
                self.attach_selected()
            elif val == "esc":
                self.filter.set("")
                self.mode = "list"
                self.reselect()
            elif val == "ctrl-c":
                self.quit = True
            elif self.filter.key(val):
                self.reselect()
        elif kind in ("char", "paste"):
            self.filter.insert(val)
            self.sel_index = 0
            self.sel_id = None
            self.reselect()

    def key_form(self, ev):
        f = self.form
        kind, val = ev[0], ev[1]
        fields = ["name", "dir"] if f["kind"] == "new" else ["name"]
        cur = f[fields[f["focus"]]]
        on_dir = fields[f["focus"]] == "dir"
        if kind == "key":
            if val in ("esc", "ctrl-c"):
                self.mode = "list"
            elif val == "enter":
                self.submit_form()
            elif val in ("up", "down"):
                f["focus"] = (f["focus"] + (1 if val == "down" else -1)) % len(fields)
            elif val == "tab":
                if on_dir:
                    self.complete_dir(1)
                else:
                    f["focus"] = (f["focus"] + 1) % len(fields)
            elif val == "shift-tab":
                if on_dir and f["cands"]:
                    self.complete_dir(-1)
                else:
                    f["focus"] = (f["focus"] - 1) % len(fields)
            elif cur.key(val):
                f["error"] = ""
                if on_dir:
                    f["cands"], f["cand_i"], f["hint"] = [], -1, "match"
        elif kind in ("char", "paste"):
            cur.insert(val)
            f["error"] = ""
            if on_dir:
                f["cands"], f["cand_i"], f["hint"] = [], -1, "match"

    def key_confirm(self, ev):
        c = self.confirm
        kind, val = ev[0], ev[1]
        if kind == "key":
            if val in ("left", "right", "tab", "shift-tab"):
                c["focus"] ^= 1
            elif val == "enter":
                if c["focus"] == 1:
                    self.do_close()
                else:
                    self.mode = "list"
            elif val in ("esc", "ctrl-c"):
                self.mode = "list"
        elif kind == "char":
            if val in "yY":
                self.do_close()
            elif val in "nNq":
                self.mode = "list"

    def on_mouse(self, button, x, y, down):
        if button in (64, 65):
            if self.mode in ("list", "filter"):
                self.move(-1 if button == 64 else 1)
            return
        if button != 0 or not down:
            return
        for x0, y0, x1, y1, action in reversed(self.hits):
            if x0 <= x < x1 and y0 <= y < y1:
                break
        else:
            return
        what = action[0]
        if what == "session" and self.mode in ("list", "filter"):
            ids = [s.id for s in self.view()]
            if action[1] in ids:
                self.select_index(ids.index(action[1]))
                last, when = self.last_click
                now = time.monotonic()
                if last == action[1] and now - when < 0.45:
                    self.attach_selected()
                    self.last_click = (None, 0.0)
                else:
                    self.last_click = (action[1], now)
        elif what == "event":
            self.handle(action[1])

    # -- drawing ---------------------------------------------------------

    def draw(self):
        w, h = self.term.size()
        cv = Canvas(w, h, S(Theme.text, Theme.base))
        self.hits = []
        if w < 38 or h < 9:
            cv.put(1, 0, fit("qindamux needs a larger window", w - 2),
                   S(Theme.dim, Theme.base))
            self.term.present(cv)
            return
        t = time.monotonic() - self.started
        top = 2 if h >= 16 else 1
        self.draw_header(cv, w, t, rule=top == 2)
        body_h = h - top - 1
        if self.zoom and self.selected() and self.mode != "filter":
            self.draw_preview(cv, 0, top, w, body_h, t)
        elif w >= 78:
            lw = max(34, min(46, int(w * 0.36)))
            self.draw_list(cv, 0, top, lw, body_h, t)
            self.draw_preview(cv, lw, top, w - lw, body_h, t)
        else:
            self.draw_list(cv, 0, top, w, body_h, t)
        self.draw_footer(cv, w, h - 1)
        self.draw_toast(cv, w, h)
        if self.mode == "form":
            self.draw_form(cv, w, h, t)
        elif self.mode == "confirm":
            self.draw_confirm(cv, w, h)
        elif self.mode == "help":
            self.draw_help(cv, w, h)
        self.term.present(cv)

    def draw_header(self, cv, w, t, rule):
        bg = Theme.base
        x = cv.gradient(2, 0, "◢◤ QINDAMUX", Theme.accent, Theme.accent2, bg, BOLD)
        count = len(self.sessions)
        if self.status == "connecting":
            sub = f"reaching {self.remote.label}"
        elif self.status == "offline":
            sub = (f"last known sessions on {self.remote.label}" if count
                   else f"waiting for {self.remote.label}")
        else:
            sub = f"{count} tmux session{'' if count == 1 else 's'} on {self.remote.label}"
        if w > 60:
            cv.put(x + 3, 0, sub, S(Theme.dim, bg))
        if self.status == "ok":
            ms = f"{self.latency * 1000:.0f} ms"
            cv.put_right(w - 2, 0, ms, S(Theme.faint, bg))
            cv.put_right(w - 3 - len(ms), 0, "● connected", S(Theme.green, bg))
        elif self.status == "connecting":
            frame = SPINNER[int(t * 10) % len(SPINNER)]
            cv.put_right(w - 2, 0, f"{frame} connecting", S(Theme.accent, bg))
        else:
            frame = SPINNER[int(t * 10) % len(SPINNER)]
            cv.put_right(w - 2, 0, f"{frame} offline, retrying", S(Theme.red, bg, BOLD))
        if rule:
            cv.st[1][:] = rule_styles(w)
            cv.ch[1][:] = "▔" * w

    def panel(self, cv, x, y, w, h, title, right="", focus=False):
        border = S(Theme.line_hi if focus else Theme.line, Theme.base)
        cv.box(x, y, w, h, border, S(Theme.text, Theme.panel))
        cv.put(x + 2, y, f" {title} ", S(Theme.text if focus else Theme.dim, Theme.base, BOLD),
               maxw=max(0, w - 4))
        if right and twidth(right) + twidth(title) + 8 < w:
            cv.put_right(x + w - 2, y, f" {right} ", S(Theme.faint, Theme.base))

    def draw_list(self, cv, x, y, w, h, t):
        view = self.view()
        total = len(self.sessions)
        right = f"{len(view)}/{total}" if self.filter.text else ""
        self.panel(cv, x, y, w, h, "Sessions", right, focus=True)
        ix, iy, iw, ih = x + 1, y + 1, w - 2, h - 2
        panel = Theme.panel
        if self.mode == "filter" or self.filter.text:
            active = self.mode == "filter"
            cv.put(ix + 1, iy, "/", S(Theme.accent, panel, BOLD))
            self.draw_field(cv, ix + 3, iy, iw - 4, self.filter, active, t, panel)
            cv.put(ix, iy + 1, "─" * iw, S(Theme.line, panel))
            iy += 2
            ih -= 2
        if not view:
            self.draw_list_empty(cv, ix, iy, iw, ih, t)
            return
        n = len(view)
        card = 3 if n * 3 - 1 <= ih else 2 if ih >= 4 else 1
        visible = max(1, (ih + (1 if card == 3 else 0)) // card)
        self.page = visible
        self.sel_index = max(0, min(n - 1, self.sel_index))
        if self.sel_index < self.scroll:
            self.scroll = self.sel_index
        if self.sel_index >= self.scroll + visible:
            self.scroll = self.sel_index - visible + 1
        self.scroll = max(0, min(self.scroll, max(0, n - visible)))
        now = self.now()
        pulse = 0.5 + 0.5 * math.sin(t * 2 * math.pi / 1.6)
        for row in range(visible):
            idx = self.scroll + row
            if idx >= n:
                break
            s = view[idx]
            cy = iy + row * card
            sel = s.id == self.sel_id
            bg = Theme.select if sel else panel
            lines = min(2, card)
            if sel:
                cv.fill(ix, cy, iw, lines, S(Theme.text, bg))
                for k in range(lines):
                    cv.put(ix, cy + k, "▌", S(Theme.accent, bg))
            self.hits.append((ix, cy, ix + iw, cy + lines, ("session", s.id)))
            live = self.is_live(s)
            if live:
                dot = ("●", S(blend(Theme.green, bg, 0.55 * (1 - pulse)), bg))
            elif s.attached:
                dot = ("●", S(Theme.yellow, bg))
            else:
                dot = ("○", S(Theme.faint, bg))
            cv.put(ix + 2, cy, dot[0], dot[1])
            # right side: bell, attached, activity
            rx = ix + iw - 1
            if live:
                label, lstyle = "live", S(Theme.green, bg)
            else:
                label, lstyle = ago(now - s.last_output), S(Theme.dim if sel else Theme.faint, bg)
            cv.put_right(rx, cy, label, lstyle)
            rx -= twidth(label) + 1
            if s.attached and iw > 30:
                cv.put_right(rx, cy, "attached", S(Theme.yellow, bg))
                rx -= 9
            if s.alerts:
                cv.put_right(rx, cy, "bell", S(Theme.red, bg, BOLD))
                rx -= 5
            name_w = max(4, rx - (ix + 4) - 1)
            cv.put(ix + 4, cy, fit(s.name, name_w),
                   S(Theme.bright if sel else Theme.text, bg, BOLD))
            if lines == 2:
                num = str(idx + 1) if idx < 9 else ""
                if num:
                    cv.put_right(ix + iw - 1, cy + 1, num, S(Theme.faint, bg))
                detail_w = iw - 6 - (2 if num else 0)
                cmd = s.command or "?"
                rest = self.describe(s)
                xx = cv.put(ix + 4, cy + 1, fit(cmd, detail_w),
                            S(Theme.accent if s.command not in SHELLS else Theme.dim, bg))
                if rest and xx + 3 < ix + 4 + detail_w:
                    xx = cv.put(xx, cy + 1, " · ", S(Theme.faint, bg))
                    cv.put(xx, cy + 1, fit(rest, ix + 4 + detail_w - xx), S(Theme.dim, bg))
        if n > visible:                              # scroll thumb on the border
            track = h - 2
            size = max(1, track * visible // n)
            pos = (track - size) * self.scroll // max(1, n - visible)
            for k in range(size):
                cv.put(x + w - 1, y + 1 + pos + k, "┃", S(Theme.accent, Theme.base))

    def describe(self, s):
        """What a session is doing: its pane title, else its folder."""
        title = s.title.strip()
        if title and title not in (s.command, self.remote.label, s.name) \
                and not title.startswith(self.remote.label + "."):
            return title
        return self.path_of(s)

    def draw_list_empty(self, cv, x, y, w, h, t):
        panel = Theme.panel
        mid = y + max(0, h // 2 - 2)
        if self.status == "connecting":
            frame = SPINNER[int(t * 10) % len(SPINNER)]
            lines = [(f"{frame} Reaching {self.remote.label}", S(Theme.accent, panel))]
        elif self.status == "offline" and not self.sessions:
            lines = [(f"Can't reach {self.remote.label}", S(Theme.red, panel, BOLD)),
                     (fit(self.error, w - 4), S(Theme.dim, panel)),
                     ("", None), ("Trying again every few seconds", S(Theme.faint, panel))]
        elif self.filter.text:
            lines = [("Nothing matches", S(Theme.dim, panel)),
                     ("esc clears the filter", S(Theme.faint, panel))]
        else:
            lines = [("No sessions yet", S(Theme.text, panel, BOLD)),
                     (f"Nothing is running in tmux on {self.remote.label}",
                      S(Theme.dim, panel)),
                     ("", None), ("Press n to start one", S(Theme.accent, panel))]
        for i, (text, style) in enumerate(lines):
            if text and mid + i < y + h:
                text = fit(text, w - 2)
                cv.put(x + (w - twidth(text)) // 2, mid + i, text, style)

    def draw_preview(self, cv, x, y, w, h, t):
        s = self.selected()
        pv = self.previews.get(s.id) if s else None
        ix, iy, iw, ih = x + 1, y + 1, w - 2, h - 2
        info = 3 if ih >= 9 else 0
        vh = ih - info
        size = ""
        if pv:
            cut = pv.width > iw - 2 or pv.height > vh
            size = f"{pv.width}×{pv.height}" + (", cropped to fit" if cut else "")
        if s and self.zoom:
            ids = [v.id for v in self.view()]
            size = f"{ids.index(s.id) + 1} of {len(ids)}" + (f"  ·  {size}" if size else "")
        self.panel(cv, x, y, w, h, s.name if s else "Preview", size, focus=self.zoom)
        panel = Theme.panel
        if not s:
            lines, style = ["Select a session to see it here"], S(Theme.faint, panel)
            if self.status == "offline":
                lines, style = textwrap.wrap(self.error, max(10, iw - 8)), S(Theme.dim, panel)
            elif not self.sessions and self.status == "ok":
                lines = ["A live view of the session appears here"]
            for i, text in enumerate(lines[:ih]):
                cv.put(ix + max(0, (iw - twidth(text)) // 2),
                       iy + max(0, (ih - len(lines)) // 2) + i, fit(text, iw), style)
            return
        if pv is None:
            frame = SPINNER[int(t * 10) % len(SPINNER)]
            text = f"{frame} loading"
            cv.put(ix + (iw - len(text)) // 2, iy + vh // 2, text, S(Theme.faint, panel))
        else:
            rows = pv.rows
            last = pv.cursor_y
            for i in range(len(rows) - 1, last, -1):
                if any(c not in ("", " ") for c, _ in rows[i]):
                    last = i
                    break
            end = min(len(rows), last + 1)
            start = max(0, end - vh)
            cv.blit(ix + 1, iy, rows[start:end], iw - 2, vh)
        if not info:
            return
        by = iy + vh
        cv.put(x, by, "├" + "─" * iw + "┤", S(Theme.line, Theme.base))
        now = self.now()
        made = f"started {ago(now - s.created)} ago"
        cv.put_right(ix + iw - 1, by + 1, made, S(Theme.faint, panel))
        cv.put(ix + 1, by + 1, "▸ ", S(Theme.accent, panel))
        cv.put(ix + 3, by + 1, fit_path(self.path_of(s), max(4, iw - 6 - len(made))),
               S(Theme.text, panel))
        who = (f"{s.attached} client{'' if s.attached == 1 else 's'} attached"
               if s.attached else "nobody attached")
        cv.put_right(ix + iw - 1, by + 2, who, S(Theme.yellow if s.attached else Theme.faint, panel))
        xx, limit = ix + 1, ix + iw - 2 - len(who)
        for win in s.wins:
            chip = f" {win.index} {win.name} "
            if xx + twidth(chip) > limit:
                cv.put(xx, by + 2, "…", S(Theme.faint, panel))
                break
            style = (S(Theme.base, Theme.accent, BOLD) if win.active and len(s.wins) > 1
                     else S(Theme.text, Theme.raised))
            xx = cv.put(xx, by + 2, chip, style) + 1

    def draw_footer(self, cv, w, y):
        bg = Theme.base
        if self.mode == "filter":
            hints = [("type", "filter", None), ("↑↓", "move", None),
                     ("enter", "attach", ("key", "enter")), ("esc", "clear", ("key", "esc"))]
        else:
            hints = [("↑↓", "move", None), ("enter", "attach", ("key", "enter")),
                     ("n", "new", ("char", "n")), ("r", "rename", ("char", "r")),
                     ("x", "close", ("char", "x")), ("/", "filter", ("char", "/")),
                     ("tab", "list" if self.zoom else "zoom", ("key", "tab")),
                     ("?", "help", ("char", "?")), ("q", "quit", ("char", "q"))]
        x = 1
        for key, label, event in hints:
            need = len(key) + len(label) + 5
            if x + need > w:
                break
            x0 = x
            x = cv.put(x, y, f" {key} ", S(Theme.text, Theme.raised, BOLD))
            x = cv.put(x + 1, y, label, S(Theme.dim, bg)) + 2
            if event and self.mode in ("list", "filter"):
                self.hits.append((x0, y, x - 2, y + 1, ("event", event)))

    def draw_toast(self, cv, w, h):
        if not self.toast:
            return
        text, kind, until = self.toast
        if time.monotonic() > until:
            self.toast = None
            return
        colour = {"ok": Theme.green, "error": Theme.red}.get(kind, Theme.accent)
        text = fit(text, w - 8)
        bw = twidth(text) + 4
        x, y = w - bw - 1, h - 1                    # over the right of the key bar
        cv.fill(x - 1, y, bw + 2, 1, S(Theme.text, Theme.base))
        cv.fill(x, y, bw, 1, S(Theme.text, Theme.raised))
        cv.put(x, y, "▌", S(colour, Theme.raised))
        cv.put(x + 2, y, text, S(Theme.bright, Theme.raised))

    def draw_field(self, cv, x, y, w, fld, active, t, bg):
        """A text box with a soft block cursor."""
        text, cur = fld.text, fld.cursor
        start = 0
        while twidth(text[start:cur]) > w - 1:
            start += 1
        shown = text[start:]
        cv.fill(x, y, w, 1, S(Theme.text, bg))
        cv.put(x, y, shown, S(Theme.bright if active else Theme.text, bg), maxw=w)
        if active:
            cx = x + twidth(text[start:cur])
            under = text[cur] if cur < len(text) else " "
            on = int(t * 1.8) % 2 == 0
            style = S(Theme.base, Theme.accent) if on else S(Theme.bright, Theme.line_hi)
            cv.put(cx, y, under, style)

    def dialog(self, cv, w, h, bw, bh, title, colour):
        cv.dim_all()
        bw = min(bw, w - 4)
        x, y = (w - bw) // 2, max(1, (h - bh) // 2 - 1)
        cv.fill(x + 2, y + 1, bw, bh, S(Theme.shadow, Theme.shadow))
        cv.box(x, y, bw, bh, S(colour, Theme.raised), S(Theme.text, Theme.raised))
        cv.put(x + 2, y, f" {title} ", S(colour, Theme.raised, BOLD), maxw=bw - 4)
        return x, y, bw

    def draw_form(self, cv, w, h, t):
        f = self.form
        bg = Theme.raised
        new = f["kind"] == "new"
        title = (f"New session on {self.remote.label}" if new
                 else f"Rename '{f['old']}'")
        cands = f.get("cands") or []
        bh = (13 + (1 if cands else 0)) if new else 8
        x, y, bw = self.dialog(cv, w, h, 58, bh, title, Theme.accent)
        ix, iw = x + 3, bw - 6
        well = Theme.base

        def box(row, label, fld, active):
            cv.put(ix, row, label, S(Theme.accent if active else Theme.dim, bg, BOLD))
            cv.fill(ix, row + 1, iw, 1, S(Theme.text, well))
            cv.put(ix, row + 1, "▎", S(Theme.accent if active else Theme.line_hi, well))
            self.draw_field(cv, ix + 2, row + 1, iw - 3, fld, active, t, well)

        box(y + 2, "Name", f["name"], f["focus"] == 0)
        row = y + 5
        if new:
            box(row, "Start in", f["dir"], f["focus"] == 1)
            row += 2
            if cands:
                first = max(0, f["cand_i"] - 1)
                label = "recent  " if f["hint"] == "recent" else "‹ " if first else ""
                xx = cv.put(ix, row, label, S(Theme.faint, bg))
                for i, c in enumerate(cands):
                    if i < first:
                        continue
                    name = c.rstrip("/").rsplit("/", 1)[-1] or c
                    if xx + twidth(name) + 2 > ix + iw:
                        cv.put(xx, row, "…", S(Theme.faint, bg))
                        break
                    style = (S(Theme.base, Theme.accent, BOLD) if i == f["cand_i"]
                             else S(Theme.dim, bg))
                    xx = cv.put(xx, row, name, style) + 2
                row += 1
            cv.put(ix, row, "tab completes folders on " + self.remote.label,
                   S(Theme.faint, bg), maxw=iw)
            row += 2
        if f["error"]:
            cv.put(ix, row, fit(f["error"], iw), S(Theme.red, bg, BOLD))
        row = y + bh - 2
        verb = "create and attach" if new else "rename"
        xx = cv.put(ix, row, " enter ", S(Theme.base, Theme.accent, BOLD))
        xx = cv.put(xx + 1, row, verb, S(Theme.text, bg)) + 3
        xx = cv.put(xx, row, " esc ", S(Theme.text, Theme.line_hi, BOLD))
        cv.put(xx + 1, row, "cancel", S(Theme.dim, bg))

    def draw_confirm(self, cv, w, h):
        c = self.confirm
        bg = Theme.raised
        x, y, bw = self.dialog(cv, w, h, 54, 9, "Close session", Theme.red)
        ix, iw = x + 3, bw - 6
        xx = cv.put(ix, y + 2, "Close ", S(Theme.text, bg))
        xx = cv.put(xx, y + 2, fit(c["name"], iw - 22), S(Theme.bright, bg, BOLD))
        cv.put(xx, y + 2, f" on {self.remote.label}?", S(Theme.text, bg), maxw=ix + iw - xx)
        if c["command"] and c["command"] not in SHELLS:
            warn = f"{c['command']} is still running in it and will be stopped."
        elif c["windows"] > 1:
            warn = f"All {c['windows']} of its windows will be closed."
        else:
            warn = "Anything running in it will be stopped."
        cv.put(ix, y + 3, fit(warn, iw), S(Theme.yellow, bg))
        if c["attached"]:
            cv.put(ix, y + 4, fit("Someone is attached to it right now.", iw),
                   S(Theme.dim, bg))
        row = y + 6
        labels = [("  Keep it  ", 0, Theme.accent), ("  Close session  ", 1, Theme.red)]
        xx = ix
        for text, i, colour in labels:
            style = (S(Theme.base, colour, BOLD) if c["focus"] == i
                     else S(Theme.dim, Theme.line))
            x0 = xx
            xx = cv.put(xx, row, text, style)
            event = ("char", "y") if i else ("key", "esc")
            self.hits.append((x0, row, xx, row + 1, ("event", event)))
            xx += 2
        cv.put_right(ix + iw, row, "y / n", S(Theme.faint, bg))

    def draw_help(self, cv, w, h):
        bg = Theme.raised
        x, y, bw = self.dialog(cv, w, h, 56, len(HELP) + 7, "Keys", Theme.accent)
        ix = x + 3
        for i, (key, text) in enumerate(HELP):
            cv.put(ix, y + 2 + i, key, S(Theme.accent, bg, BOLD))
            cv.put(ix + 12, y + 2 + i, fit(text, bw - 18), S(Theme.text, bg))
        detach = self.prefix.replace("C-", "Ctrl-")
        cv.put(ix, y + len(HELP) + 3, fit(f"Inside a session, {detach} then d comes back here.",
                                          bw - 6), S(Theme.dim, bg))
        cv.put(ix, y + len(HELP) + 4, "Any key closes this.", S(Theme.faint, bg))

    # -- main loop -------------------------------------------------------

    def frame_delay(self):
        """Seconds until the next redraw when nothing else happens."""
        s = self.selected()
        if self.status != "ok" or self.mode in ("form", "filter") \
                or (s and s.id not in self.previews):
            return 0.1                      # a spinner or text cursor is on screen
        if self.toast or any(self.is_live(s) for s in self.view()):
            return 0.25                     # a slow pulse
        return 1.0

    def run(self):
        signal.signal(signal.SIGWINCH, self.wake)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda *_: sys.exit(0))
        self.term.enter()
        self.poller.start()
        fd = self.term.fd_in
        try:
            while not self.quit:
                self.draw()
                ready, _, _ = select.select([fd, self.wake_r], [], [], self.frame_delay())
                if self.wake_r in ready:
                    os.read(self.wake_r, 4096)
                if fd in ready:
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    self.input.feed(data)
                    events = self.input.parse()
                    while self.input.pending():
                        if select.select([fd], [], [], 0.04)[0]:
                            self.input.feed(os.read(fd, 4096))
                            events += self.input.parse()
                        else:
                            events += self.input.parse(flush=True)
                    for ev in events:
                        self.handle(ev)
                        if self.quit:
                            break
                while True:
                    try:
                        self.on_snapshot(self.poller.results.get_nowait())
                    except queue.Empty:
                        break
        finally:
            self.poller.stopped = True
            self.poller.resume()
            self.term.leave()
            # Let a refresh that is under way finish first; started after the
            # close, it would open a new shared connection that outlives us.
            if self.poller.is_alive():
                self.poller.join(timeout=3)
            self.remote.close()


# --------------------------------------------------------------------------
# Command line

def print_list(remote):
    snap = remote.snapshot(want_links=True)
    if not snap.ok:
        print(f"qindamux: cannot reach {remote.label}: {snap.error}", file=sys.stderr)
        return 1
    if not snap.sessions:
        print(f"No tmux sessions on {remote.label}.")
        return 0
    width = max(len(s.name) for s in snap.sessions)
    for s in snap.sessions:
        state = "attached" if s.attached else "detached"
        idle = ago(snap.now - s.last_output)
        print(f"{s.name:<{width}}  {s.windows} win  {state:<8}  idle {idle:>4}  "
              f"{s.command}  {pretty_path(s.path, snap.home, snap.links or {})}")
    return 0


def main(argv=None):
    global TRUECOLOR
    ap = argparse.ArgumentParser(
        prog="qindamux",
        description="Pick, create, rename and close tmux sessions on another machine.")
    ap.add_argument("session", nargs="?",
                    help="attach straight to this session, creating it if needed")
    ap.add_argument("-H", "--host", default=os.environ.get("QINDAMUX_HOST", DEFAULT_HOST),
                    help="ssh host that runs tmux (default: %(default)s)")
    ap.add_argument("-l", "--local", action="store_true",
                    help="use tmux on this machine instead of ssh")
    ap.add_argument("-L", "--socket-name", metavar="NAME",
                    help="tmux server socket name, as in tmux -L")
    ap.add_argument("--list", action="store_true", help="print the sessions and exit")
    ap.add_argument("--once", action="store_true",
                    help="exit after the first session is detached")
    ap.add_argument("--no-mouse", action="store_true", help="do not capture the mouse")
    ap.add_argument("--version", action="version", version=f"qindamux {__version__}")
    args = ap.parse_args(argv)

    local = args.local or args.host in ("local", "localhost",
                                        socket.gethostname().split(".")[0])
    remote = Remote(args.host, local=local, socket_name=args.socket_name)
    try:
        if args.list or not (sys.stdin.isatty() and sys.stdout.isatty()):
            return print_list(remote)
        if args.session:
            name = args.session.replace(".", "_").replace(":", "_")
            return subprocess.call(remote.attach_argv(name, create=True))
        colorterm = os.environ.get("COLORTERM", "").lower()
        TRUECOLOR = colorterm in ("truecolor", "24bit") or "direct" in os.environ.get("TERM", "")
        sgr.cache_clear()
        App(remote, Terminal(mouse=not args.no_mouse), once=args.once).run()
        return 0
    finally:
        remote.close()


if __name__ == "__main__":
    sys.exit(main())
