# SPDX-License-Identifier: MIT
"""Offline checks for qindamux. Nothing here opens a terminal or uses ssh."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import qindamux as q  # noqa: E402

FG, BG = (200, 200, 200), (10, 10, 10)


class TextTests(unittest.TestCase):
    def test_widths(self):
        self.assertEqual(q.twidth("abc"), 3)
        self.assertEqual(q.twidth("日本"), 4)
        self.assertEqual(q.twidth("é"), 1)          # combining accent
        self.assertEqual(q.twidth("\x07"), 0)

    def test_fit(self):
        self.assertEqual(q.fit("hello", 5), "hello")
        self.assertEqual(q.fit("hello world", 6), "hello…")
        self.assertEqual(q.twidth(q.fit("日本語のテキスト", 7)), 7)
        self.assertEqual(q.fit("anything", 0), "")

    def test_fit_path_keeps_both_ends(self):
        out = q.fit_path("~/work/Games/Project/deep/folder", 20)
        self.assertLessEqual(q.twidth(out), 20)
        self.assertTrue(out.startswith("~/…/"))
        self.assertTrue(out.endswith("folder"))

    def test_ago(self):
        self.assertEqual(q.ago(5), "5s")
        self.assertEqual(q.ago(125), "2m")
        self.assertEqual(q.ago(7300), "2h")
        self.assertEqual(q.ago(200000), "2d")
        self.assertEqual(q.ago(-3), "0s")

    def test_pretty_path(self):
        links = {"/mnt/archive/work": "/home/u/work"}
        self.assertEqual(q.pretty_path("/mnt/archive/work/a", "/home/u", links), "~/work/a")
        self.assertEqual(q.pretty_path("/home/u", "/home/u", {}), "~")
        self.assertEqual(q.pretty_path("/home/user2/x", "/home/u", {}), "/home/user2/x")
        self.assertEqual(q.pretty_path("/mnt/archive/workshop", "/home/u", links),
                         "/mnt/archive/workshop")


class AnsiTests(unittest.TestCase):
    def test_plain_rows(self):
        rows = q.parse_ansi("ab\ncd\n", FG, BG)
        self.assertEqual([[c for c, _ in r] for r in rows], [["a", "b"], ["c", "d"]])
        self.assertEqual(rows[0][0][1], (FG, BG, 0))

    def test_colour_carries_across_lines(self):
        rows = q.parse_ansi("\x1b[31mred\nstill\x1b[0m plain\n", FG, BG)
        self.assertEqual(rows[0][0][1][0], 1)
        self.assertEqual(rows[1][0][1][0], 1)
        self.assertEqual(rows[1][-1][1], (FG, BG, 0))

    def test_extended_colours(self):
        rows = q.parse_ansi("\x1b[38;5;214;48;2;1;2;3mX\x1b[38:2::9:8:7mY\x1b[97;104mZ", FG, BG)
        self.assertEqual(rows[0][0][1], (214, (1, 2, 3), 0))
        self.assertEqual(rows[0][1][1][0], (9, 8, 7))
        self.assertEqual(rows[0][2][1][:2], (15, 12))

    def test_attributes_and_reverse(self):
        rows = q.parse_ansi("\x1b[1;4mA\x1b[22;24mB\x1b[7mC", FG, BG)
        self.assertEqual(rows[0][0][1][2], q.BOLD | q.UNDER)
        self.assertEqual(rows[0][1][1][2], 0)
        self.assertEqual(rows[0][2][1], (BG, FG, 0))       # reverse swaps the colours

    def test_wide_and_combining(self):
        rows = q.parse_ansi("日é", FG, BG)
        self.assertEqual([c for c, _ in rows[0]], ["日", "", "é"])

    def test_other_sequences_are_skipped(self):
        text = "\x1b]8;;http://x\x1b\\link\x1b]8;;\x07\x1b[2K\x1b(B!"
        rows = q.parse_ansi(text, FG, BG)
        self.assertEqual("".join(c for c, _ in rows[0]), "link!")

    def test_line_drawing_charset(self):
        rows = q.parse_ansi("\x0elqk\x0fq", FG, BG)
        self.assertEqual("".join(c for c, _ in rows[0]), "┌─┐q")

    def test_garbage_does_not_raise(self):
        q.parse_ansi("\x1b[38;5m\x1b[38;2;1m\x1b[;;m\x1b[x:ym\x1b[", FG, BG)
        q.parse_ansi("\x1b", FG, BG)
        q.parse_ansi("\x1b]never closed", FG, BG)


class InputTests(unittest.TestCase):
    def parse(self, data, flush=False):
        inp = q.Input()
        inp.feed(data)
        return inp.parse(flush), inp

    def test_keys(self):
        ev, _ = self.parse(b"\x1b[A\x1b[B\x1bOC\x1b[3~\x1b[5~\r\x7f\t\x03q")
        self.assertEqual(ev, [("key", "up"), ("key", "down"), ("key", "right"),
                              ("key", "delete"), ("key", "pgup"), ("key", "enter"),
                              ("key", "backspace"), ("key", "tab"), ("key", "ctrl-c"),
                              ("char", "q")])

    def test_lone_escape_waits_then_flushes(self):
        ev, inp = self.parse(b"\x1b")
        self.assertEqual(ev, [])
        self.assertTrue(inp.pending())
        self.assertEqual(inp.parse(flush=True), [("key", "esc")])
        self.assertFalse(inp.pending())

    def test_split_sequences(self):
        inp = q.Input()
        inp.feed(b"\x1b[")
        self.assertEqual(inp.parse(), [])
        inp.feed(b"B")
        self.assertEqual(inp.parse(), [("key", "down")])
        inp.feed("é".encode()[:1])
        self.assertEqual(inp.parse(), [])
        inp.feed("é".encode()[1:])
        self.assertEqual(inp.parse(), [("char", "é")])

    def test_mouse(self):
        ev, _ = self.parse(b"\x1b[<0;10;5M\x1b[<0;10;5m\x1b[<65;1;1M")
        self.assertEqual(ev, [("mouse", 0, 9, 4, True), ("mouse", 0, 9, 4, False),
                              ("mouse", 65, 0, 0, True)])

    def test_old_style_mouse_reports_are_swallowed(self):
        ev, inp = self.parse(b"\x1b[M xy" + b"q")
        self.assertEqual(ev, [("char", "q")])
        ev, inp = self.parse(b"\x1b[M x")             # incomplete: wait for the rest
        self.assertEqual(ev, [])
        self.assertTrue(inp.pending())

    def test_paste(self):
        ev, _ = self.parse(b"\x1b[200~two words\x1b[201~x")
        self.assertEqual(ev, [("paste", "two words"), ("char", "x")])

    def test_unknown_sequences_are_dropped(self):
        ev, inp = self.parse(b"\x1b[1;5P\x1b[?62;4c\x1bz")
        self.assertEqual(ev, [])
        self.assertFalse(inp.pending())


class FieldTests(unittest.TestCase):
    def test_editing(self):
        f = q.Field("abc")
        f.key("left")
        f.insert("X")
        self.assertEqual((f.text, f.cursor), ("abXc", 3))
        f.key("backspace")
        f.key("home")
        f.key("delete")
        self.assertEqual(f.text, "bc")
        f.set("~/one/two")
        f.key("ctrl-w")
        self.assertEqual(f.text, "~/one/")
        f.key("ctrl-u")
        self.assertEqual(f.text, "")
        self.assertFalse(f.key("up"))

    def test_insert_strips_control_characters(self):
        f = q.Field()
        f.insert("a\nb\x1b[c")
        self.assertEqual(f.text, "ab[c")


class CanvasTests(unittest.TestCase):
    def setUp(self):
        self.style = q.S(FG, BG)

    def test_put_clips(self):
        cv = q.Canvas(5, 1, self.style)
        cv.put(3, 0, "abcdef", self.style)
        cv.put(-2, 0, "xyz", self.style)
        cv.put(0, 5, "nowhere", self.style)
        self.assertEqual("".join(cv.ch[0]), "z  ab")

    def test_wide_characters(self):
        cv = q.Canvas(6, 1, self.style)
        cv.put(0, 0, "日本", self.style)
        self.assertEqual(cv.ch[0][:4], ["日", "", "本", ""])
        cv.put(1, 0, "x", self.style)                  # lands on the second half
        self.assertEqual(cv.ch[0][:2], [" ", "x"])
        cv2 = q.Canvas(3, 1, self.style)
        cv2.put(2, 0, "日", self.style)                 # does not fit: left alone
        self.assertEqual(cv2.ch[0], [" ", " ", " "])

    def test_row_string_resyncs_after_wide(self):
        cv = q.Canvas(6, 1, self.style)
        cv.put(0, 0, "日a", self.style)
        row = cv.row_string(0)
        self.assertIn("日\x1b[3G", row)
        self.assertTrue(row.endswith("a   "))

    def test_row_string_groups_styles(self):
        cv = q.Canvas(6, 1, self.style)
        other = q.S((1, 2, 3), BG, q.BOLD)
        cv.put(2, 0, "hi", other)
        row = cv.row_string(0)
        self.assertEqual(row.count("\x1b["), 3)
        self.assertEqual(row.replace(q.sgr(self.style), "").replace(q.sgr(other), ""),
                         "  hi  ")

    def test_blit_clips_wide_character(self):
        cv = q.Canvas(10, 2, self.style)
        rows = q.parse_ansi("ab日\nz", FG, BG)
        cv.blit(1, 0, rows, 3, 2)
        self.assertEqual(cv.ch[0][:5], [" ", "a", "b", " ", " "])
        self.assertEqual(cv.ch[1][1], "z")

    def test_box(self):
        cv = q.Canvas(4, 3, self.style)
        cv.box(0, 0, 4, 3, self.style)
        self.assertEqual(["".join(r) for r in cv.ch], ["╭──╮", "│  │", "╰──╯"])


def sample_reply(marker, preview_body="hello\n@@other preview $9\nworld\n"):
    s_line = "\t".join(["$1", "main", "2", "1", "100", "190", "", "zsh", "/home/u/work",
                        "qinda"])
    t_line = "\t".join(["$2", "odd name", "1", "0", "50", "150", "1", "claude", "/mnt/x/p",
                        "✳ Task"])
    w = ["\t".join(["$1", "1", "zsh", "1", "1", "*", "195", "zsh"]),
         "\t".join(["$1", "2", "logs", "0", "2", "-", "120", "tail"]),
         "\t".join(["$2", "1", "claude", "1", "1", "*", "180", "claude"])]
    return (f"{marker} time 200\n{marker} home /home/u\n{marker} host qinda\n"
            f"{marker} links\n{marker} link /home/u/proj\t/mnt/x/p\n"
            f"{marker} sessions\n{s_line}\n{t_line}\n{marker} windows\n" + "\n".join(w) +
            f"\n{marker} prefix C-a\n{marker} preview $1 80 24 3\n{preview_body}"
            f"{marker} end\n")


class SnapshotTests(unittest.TestCase):
    def test_parse(self):
        snap = q.parse_snapshot(sample_reply("@@abc"), "@@abc")
        self.assertTrue(snap.ok)
        self.assertEqual((snap.now, snap.home, snap.prefix), (200.0, "/home/u", "C-a"))
        self.assertEqual(snap.links, {"/mnt/x/p": "/home/u/proj"})
        self.assertEqual([s.name for s in snap.sessions], ["main", "odd name"])
        main, odd = snap.sessions
        self.assertEqual((main.windows, main.attached, len(main.wins)), (2, 1, 2))
        self.assertEqual(main.last_output, 195)
        self.assertEqual((odd.alerts, odd.title, odd.command), ("1", "✳ Task", "claude"))
        pv = snap.previews["$1"]
        self.assertEqual((pv.width, pv.height, pv.cursor_y), (80, 24, 3))
        # a pane line that merely looks like a marker stays part of the preview
        self.assertEqual(["".join(c for c, _ in r) for r in pv.rows],
                         ["hello", "@@other preview $9", "world"])

    def test_truncated_reply_is_an_error(self):
        text = sample_reply("@@abc").replace("@@abc end\n", "")
        self.assertFalse(q.parse_snapshot(text, "@@abc").ok)

    def test_no_server(self):
        text = "@@m time 5\n@@m home /h\n@@m empty\nno server running on /tmp/x\n@@m end\n"
        snap = q.parse_snapshot(text, "@@m")
        self.assertTrue(snap.ok)
        self.assertEqual(snap.sessions, [])
        self.assertIn("no server", snap.note)


class RemoteTests(unittest.TestCase):
    def test_folder_quoting(self):
        self.assertEqual(q.Remote._dir_expr("~"), '"$HOME"')
        self.assertEqual(q.Remote._dir_expr(""), '"$HOME"')
        self.assertEqual(q.Remote._dir_expr("~/a b"), '"$HOME"\'/a b\'')
        self.assertEqual(q.Remote._dir_expr("/x; rm -rf /"), "'/x; rm -rf /'")
        self.assertEqual(q.Remote._dir_expr("~user"), "'~user'")

    def test_attach_command_quotes_the_target(self):
        r = q.Remote("box", socket_name="alt sock")
        argv = r.attach_argv("$3")
        self.assertEqual(argv[-1], "tmux -L 'alt sock' attach-session -t '$3'")
        self.assertEqual(argv[-2], "box")
        self.assertIn("-t", argv)
        made = r.attach_argv("it's", create=True)[-1]
        self.assertTrue(made.endswith("new-session -A -s 'it'\"'\"'s'"))

    def test_local_mode_needs_no_ssh(self):
        r = q.Remote("box", local=True)
        self.assertEqual(r.attach_argv("$1")[:2], ["sh", "-c"])
        self.assertIsNone(r.control)
        other = q.Remote("box", local=True, socket_name="alt")
        self.assertEqual(other.attach_argv("$1")[2],
                         "unset TMUX; tmux -L alt attach-session -t '$1'")


class FakeTerminal:
    fd_in = 0
    prev = None

    def __init__(self, size=(120, 34)):
        self._size = size
        self.frames = 0

    def size(self):
        return self._size

    def present(self, cv):
        self.frames += 1
        self.text = ["".join(cv.ch[y]) for y in range(cv.h)]


class FakeRemote:
    label = "qinda"

    def __init__(self):
        self.calls = []

    def kill(self, sid):
        self.calls.append(("kill", sid))
        return True, ""

    def rename(self, sid, name):
        self.calls.append(("rename", sid, name))
        return True, ""

    def create(self, name, folder):
        self.calls.append(("create", name, folder))
        return False, "duplicate session: " + name

    def complete_dir(self, prefix):
        return ["/home/u/work/alpha/", "/home/u/work/alto/"]


class AppTests(unittest.TestCase):
    def setUp(self):
        self.remote = FakeRemote()
        self.term = FakeTerminal()
        self.app = q.App(self.remote, self.term)
        self.app.attached = []
        self.app.attach = lambda target, name, create=False: self.app.attached.append(target)
        self.app.on_snapshot(q.parse_snapshot(sample_reply("@@abc"), "@@abc"))

    def keys(self, *events):
        for ev in events:
            self.app.handle(ev if isinstance(ev, tuple) else
                            ("char", ev) if len(ev) == 1 else ("key", ev))

    def test_snapshot_selects_first_and_asks_for_previews(self):
        self.assertEqual(self.app.sel_id, "$1")
        self.assertEqual(self.app.poller.targets, ("$1", "$2"))
        self.assertEqual(self.app.path_of(self.app.sessions[1]), "~/proj")

    def test_selection_survives_refresh_and_removal(self):
        self.keys("down")
        self.assertEqual(self.app.sel_id, "$2")
        self.app.on_snapshot(q.parse_snapshot(sample_reply("@@abc"), "@@abc"))
        self.assertEqual(self.app.sel_id, "$2")
        snap = q.parse_snapshot(sample_reply("@@abc"), "@@abc")
        snap.sessions = snap.sessions[:1]
        self.app.on_snapshot(snap)
        self.assertEqual(self.app.sel_id, "$1")

    def test_offline_keeps_the_last_list(self):
        self.app.on_snapshot(q.Snapshot(ok=False, error="ssh: no route"))
        self.assertEqual(self.app.status, "offline")
        self.assertEqual(len(self.app.sessions), 2)
        self.app.draw()

    def test_enter_and_digits_attach(self):
        self.keys("enter", "2", "9")
        self.assertEqual(self.app.attached, ["$1", "$2"])

    def test_close_needs_an_explicit_yes(self):
        self.keys("x")
        self.assertEqual(self.app.mode, "confirm")
        self.keys("enter")                       # the default button keeps it
        self.assertEqual((self.app.mode, self.remote.calls), ("list", []))
        self.keys("x", "esc", "x", "n")
        self.assertEqual(self.remote.calls, [])
        self.keys(("paste", "xy"), "d")          # pasted text and "d" never close anything
        self.assertEqual((self.app.mode, self.remote.calls), ("list", []))
        self.keys("x", "right", "enter")
        self.assertEqual(self.remote.calls, [("kill", "$1")])
        self.assertEqual([s.id for s in self.app.sessions], ["$2"])
        self.keys("x", "y")
        self.assertEqual(self.remote.calls[-1], ("kill", "$2"))

    def test_rename(self):
        self.keys("r", "ctrl-u", ("paste", "new.name"), "enter")
        self.assertEqual(self.remote.calls, [("rename", "$1", "new_name")])
        self.assertEqual(self.app.mode, "list")
        self.keys("r", "enter")                  # unchanged name: nothing to do
        self.assertEqual(len(self.remote.calls), 1)

    def test_new_session_form_reports_problems(self):
        self.keys("n", "enter")
        self.assertEqual(self.app.form["error"], "Give the session a name")
        self.keys(("paste", "main"), "enter")
        self.assertIn("already exists", self.app.form["error"])
        self.assertEqual(self.remote.calls, [])
        self.keys("ctrl-u", ("paste", "fresh"), "enter")
        self.assertEqual(self.remote.calls, [("create", "fresh", "~")])
        self.assertEqual(self.app.form["error"], "A session with that name already exists")
        self.assertEqual(self.app.mode, "form")
        self.keys("esc")
        self.assertEqual(self.app.mode, "list")

    def test_folder_completion_cycles(self):
        self.keys("n", "down", "ctrl-u", ("paste", "~/work/al"), "tab")
        f = self.app.form
        self.assertEqual(f["dir"].text, "~/work/al")
        self.assertEqual(len(f["cands"]), 2)
        self.keys("tab")
        self.assertEqual(f["dir"].text, "~/work/alpha/")
        self.keys("tab")
        self.assertEqual(f["dir"].text, "~/work/alto/")
        self.keys("shift-tab")
        self.assertEqual(f["dir"].text, "~/work/alpha/")
        self.keys("x")                           # typing drops the suggestions
        self.assertEqual(f["cands"], [])

    def test_recent_folders_are_offered_first(self):
        self.keys("n")
        self.assertEqual(self.app.form["cands"], ["~/work", "~/proj"])
        self.keys("down", "tab")
        self.assertEqual(self.app.form["dir"].text, "~/work")

    def test_filter(self):
        self.keys("/", "o", "d", "d")
        self.assertEqual([s.name for s in self.app.view()], ["odd name"])
        self.assertEqual(self.app.sel_id, "$2")
        self.keys("enter")
        self.assertEqual(self.app.attached, ["$2"])
        self.keys("esc")
        self.assertEqual(len(self.app.view()), 2)
        self.assertFalse(self.app.quit)
        self.keys("esc")
        self.assertTrue(self.app.quit)

    def test_mouse_click_and_double_click(self):
        self.app.draw()
        hit = next(h for h in self.app.hits if h[4] == ("session", "$2"))
        click = ("mouse", 0, hit[0] + 2, hit[1], True)
        self.keys(click)
        self.assertEqual((self.app.sel_id, self.app.attached), ("$2", []))
        self.keys(click)
        self.assertEqual(self.app.attached, ["$2"])
        self.keys(("mouse", 64, 0, 0, True))
        self.assertEqual(self.app.sel_id, "$1")

    def test_draws_at_every_size_and_mode(self):
        for size in ((200, 60), (120, 34), (78, 24), (60, 16), (40, 10), (38, 9), (20, 5)):
            self.term._size = size
            for opener in ("", "n", "r", "x", "?", "/", "z"):
                self.app.mode, self.app.zoom = "list", False
                if opener:
                    self.keys(opener)
                self.app.draw()
                self.assertEqual(len(self.term.text), size[1])
                self.assertTrue(all(q.twidth(row) == size[0] for row in self.term.text))
        self.assertIn("qindamux needs", self.term.text[0])

    def test_zoom_shows_only_the_preview(self):
        self.keys("tab")
        self.app.draw()
        self.assertFalse(any("Sessions" in row for row in self.term.text))
        self.assertTrue(any("1 of 2" in row for row in self.term.text))
        self.keys("down")
        self.assertEqual(self.app.sel_id, "$2")
        self.keys("esc")                         # leaves zoom, does not quit
        self.assertEqual((self.app.zoom, self.app.quit), (False, False))
        self.app.draw()
        self.assertTrue(any("Sessions" in row for row in self.term.text))

    def test_empty_state(self):
        self.app.sessions = []
        self.app.reselect()
        self.app.draw()
        self.assertTrue(any("No sessions yet" in row for row in self.term.text))
        self.keys("enter", "x", "r")             # nothing selected: all harmless
        self.assertEqual((self.app.mode, self.app.attached, self.remote.calls),
                         ("list", [], []))


if __name__ == "__main__":
    unittest.main()
