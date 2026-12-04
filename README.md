<div align="center">
<img src="monogram.svg" alt="session-manager monogram" width="128">

# session-manager

</div>

session-manager is a tool that lets you save your Sway or i3 desktop session and restore it later. It remembers your window layout and the state of your terminals. I use it in [my dotfiles setup](https://github.com/athaurian/dotfiles), where powering off saves my session and the next login offers to bring it back.

## Requirements and installation

- **Runtime:** Python `3.11+` and a `/proc` filesystem.
- **Compositor:** Sway or i3. Use `xdotool` or `xprop` on i3 for process ids.
- **Optional:** `notify-send` for notifications and `kitty` for terminal restore.

Install with `uv`, or use `session-manager-git` from [`forge`](https://github.com/athaurian/forge) on Arch Linux:

```bash
uv tool install git+https://github.com/athaurian/session-manager
```

A checkout also works directly via `./bin/session-manager`.

## Usage

```bash
session-manager save                  # snapshot windows, the hidden scratchpad, and background apps
session-manager save --force          # save even when the current session is empty
session-manager restore               # relaunch saved windows onto their original workspaces
session-manager restore --workspace 2 # restore only workspace 2
session-manager has-session           # exit 0 if a non-empty saved session exists, 1 otherwise
session-manager diff                  # compare live windows against the last saved snapshot
```

Pass `-q` / `--quiet` to suppress desktop notifications.

### Exit codes

| Command        | Exit `0`                                                   | Exit `1`                                     | Exit `2`              | Exit `3`           |
| :------------- | :--------------------------------------------------------- | :------------------------------------------- | :-------------------- | :----------------- |
| `save`         | Snapshot written                                           | Compositor unreachable or state write failed | Invalid CLI arguments | Empty save skipped |
| `diff`         | Diff printed                                               | Saved session or live tree unreadable        | Invalid CLI arguments |                    |
| `has-session`  | Valid non-empty session file exists                        | Missing, empty, or invalid session file      | Invalid CLI arguments |                    |
| `restore`      | Completed, including partial restores or no saved session | Compositor unreachable                       | Invalid CLI arguments |                    |

`save` exits `3` when an empty session would replace a populated state file. The state file and backups stay in place. `restore` returns `0` on partial restores so unattended startup does not treat a missing app as a fatal session failure.

## Behavior

- **Backups:** Each `save` rotates the previous state file to `.1`, `.2`, and `.3`. An empty session does not overwrite a populated state file unless `--force` is passed.
- **Socket repair:** After a compositor restart, stale `SWAYSOCK` or `I3SOCK` values are replaced by probing live sockets under `$XDG_RUNTIME_DIR`.
- **Browser placement:** `--workspace N` pins a fallback browser window when the browser's own session restore would choose the focused workspace.
- **Dropdown terminal:** It is saved in the hidden scratchpad and restored parked for its keybind. It does not count as restorable content on its own.

## Environment and paths

| Variable | Effect |
| :--- | :--- |
| `SESSION_MANAGER_BACKEND` | Pins the backend to `i3` or `sway` instead of detecting it. |
| `SESSION_MANAGER_SOCK` | Uses this IPC socket path instead of socket discovery. |
| `SWAY_SESSION_IPC_REQUEST_TIMEOUT` | Sets the IPC request timeout in seconds. |
| `SWAY_SESSION_SKIP_DAEMON_CHECKS` | Set to `1` to skip background daemon checks during restore. |

The state file is `$XDG_STATE_HOME/sway_session.json` or `$XDG_STATE_HOME/i3_session.json`, defaulting to `~/.local/state`. Paths are resolved when the command starts.

## Known limitations

- **In-app state:** Unsaved editor text and shell history depend on the application itself.
- **Window swaps and late moves:** A replaced window can be reported missing, and a window moved after restore needs another restore to return it. No background watcher tracks moves.
- **Filtered restores:** A `--workspace` restore opens blank Helium windows because the browser does not report page URLs to the compositor.
- **i3 geometry:** Client geometry is derived from `window_rect` when i3 exposes it. Missing data produces a precise failure.
- **Neovim without a socket:** `save` records `nvim_type: unknown` when no IPC socket exists. The terminal is still restored.
- **Multi-instance apps:** Applications that fold a new invocation into an existing window can be placed on the focused workspace.

## Development

```bash
make check       # lint, format check, type check, and unit tests
make integration # i3 and Sway roundtrips in Docker
make bench       # restore benchmark in headless Sway
make test        # unit tests only
make format      # apply Ruff fixes and formatting
```

## License

MIT
