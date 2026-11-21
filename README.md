# QindaMux

A terminal menu for the tmux sessions on another machine. Run `qindamux` on
the laptop to see every session on `qinda`, watch a live preview of each one,
and attach, create, rename or close them. Detaching from a session returns to
the menu.

It is one Python file with no dependencies beyond the standard library and the
`ssh` client. tmux only needs to be installed on the machine that runs the
sessions.

## Use

```sh
qindamux                 # menu for the sessions on qinda
qindamux work            # attach straight to "work", creating it if needed
qindamux --list          # print the sessions and exit
qindamux -H otherhost    # any host your ssh config can reach without a prompt
qindamux --local         # sessions on this machine, without ssh
```

`QINDAMUX_HOST` changes the default host. `-L NAME` selects another tmux
server, as `tmux -L NAME` does. `--once` exits after the first detach instead
of returning to the menu. `--no-mouse` leaves the mouse to the terminal.

### Keys

| Key | Action |
|---|---|
| `↑` `↓` or `j` `k`, `PgUp` `PgDn`, `Home` `End` | move through the sessions |
| `Enter` | attach to the selected session |
| `1` to `9` | attach to a session by its number |
| `n` | create a session: name it and choose its starting folder |
| `r` | rename the selected session |
| `x` | close the selected session, after a confirmation |
| `/` | filter by name, program, title or folder |
| `Tab` or `Space` | zoom the preview to the whole window, and back |
| `R` | refresh now |
| `?` | show the keys |
| `q` or `Esc` | quit |

The mouse works too: click to select, double-click to attach, scroll to move.

In the new-session dialog, `Tab` in the folder box completes folder names on
the other machine, and offers the folders your existing sessions use.

Closing a session always asks first, and the default answer keeps it. The
dialog names the program still running in the session.

## What the list shows

Each session shows its name, the program in its active pane, and that pane's
title, which for coding agents is the task they are working on. Sessions with
no useful title show their folder. On the right is `live` while the session is
producing output, or the time since it last did; `attached` when another
client is connected; and `bell` when a window has rung.

The preview is the active pane of the selected session, refreshed about once a
second. A pane wider or taller than the preview is cut at the right and the
top, so the prompt stays visible.

## How it works

All tmux commands run on the other machine over one shared ssh connection
(`ControlMaster`), opened when the menu starts and closed when it quits. A
refresh is a single round trip that returns the session list, the window list
and the previews. Attaching runs `ssh -t <host> tmux attach-session` in the
foreground, so the session behaves exactly as it does when attached by hand.

Sessions are addressed by their tmux id (`$3`), never by name, so a session
whose name is a prefix of another cannot be confused with it.

## Tests

```sh
python3 -m unittest -q tests.test_qindamux
```

The tests are offline: they cover the colour parser, key and mouse decoding,
the reply parser, drawing at every size, and the menu logic against a stand-in
for the other machine.

## Trying changes safely

Never try closing or renaming against the sessions you care about. Give tmux
a second, throwaway server and point the menu at it:

```sh
ssh qinda 'tmux -L sandbox new-session -d -s one; tmux -L sandbox new-session -d -s two'
python3 qindamux.py -L sandbox      # sees only "one" and "two"
ssh qinda 'tmux -L sandbox kill-server'
```

## Packaging

Installed through Portage as `app-misc/qindamux` from the `qindaqt` overlay.
