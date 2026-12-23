# Claude Sessions for Decky Loader

A [Decky Loader](https://decky.xyz) plugin that lets you manage your
[Claude Code](https://docs.claude.com/en/docs/claude-code) sessions from Steam
Big Picture / Steam Deck Game Mode.

- **Browse folders and sessions** from the Quick Access Menu: the folders on
  this device you've used Claude Code in, each with its sessions, plus the
  most recent sessions across all of them. Start a new session in a folder
  from there. (These are local folders, not claude.ai projects.)
- **Read a session** in a full-screen view that's navigable with the D-pad
  (Back or B returns to the panel):
  your prompts, Claude's replies and a compact line per tool call.
- **Continue a session** by typing a prompt (the Steam on-screen keyboard
  opens). Claude's reply streams in live, and you can stop it.
- **Start a new session** in any folder, picked from recent folders or with
  the folder browser.
- **Remote Control**: continue a session from claude.ai/code or the Claude app
  on any device (laptop, phone, tablet), or run the Remote Control server so
  you can start new sessions on the Deck from them. Both keep running in Game
  Mode.

## Install

The plugin isn't in the Decky Loader store yet, so install it from this
repository's releases. Set up the [requirements](#requirements) first.

1. Install [Decky Loader](https://decky.xyz) on your Steam Deck.
2. In Game Mode, open Decky's settings, turn on **Developer mode**, then go to
   **Developer** › **Install plugin from URL** and enter:

   ```
   https://github.com/brunoccst/claude-decky-loader-plugin/releases/latest/download/claude-sessions.zip
   ```

3. Open **Claude Sessions** from the Quick Access Menu.

Or download `claude-sessions.zip` from the
[latest release](https://github.com/brunoccst/claude-decky-loader-plugin/releases/latest),
copy it to the Deck, and use **Developer** › **Install plugin from ZIP file**
instead.

After that, the plugin updates itself (see [Updates](#updates)).

## Remote Control at boot, without Decky

The background service can be installed by itself, so Remote Control works
even when Decky Loader doesn't. In Desktop Mode, open Konsole and run (Bash,
because the Deck has no PowerShell; no sudo needed):

```bash
curl -fsSL https://raw.githubusercontent.com/brunoccst/claude-decky-loader-plugin/main/install-service.sh | bash
```

Claude Code has to be installed and signed in first (see
[Requirements](#requirements)). You don't need to update the plugin first: the
service installed this way runs its own copy of the code (in
`~/.local/share/claude-sessions-standalone`), so an older plugin can't put its
older service back. Updating the plugin to 0.6.0 or later hands the service
back to the plugin. Run the command again to get a newer version without Decky.

To remove a service installed this way, in Konsole (Bash):

```bash
systemctl --user disable --now claude-sessions
rm -r ~/.config/systemd/user/claude-sessions.service* ~/.local/share/claude-sessions*
systemctl --user daemon-reload
```

### Decky is broken

Remote Control keeps running without Decky. To check on it, in Konsole:

```bash
systemctl --user status claude-sessions
journalctl --user -u claude-sessions -n 50
```

The log shows each start, why it stopped and when it tries again. If it says
you aren't logged in, run `claude`, sign in and exit; it recovers within five
minutes.

## How it works

The plugin talks to the Claude Code CLI installed on the same machine, so it
uses your own login (Pro/Max plan or API key) and the same sessions you see
in `claude --resume` on the desktop.

- Sessions are read from Claude Code's transcript store,
  `~/.claude/projects/<project>/<session-id>.jsonl` (or `$CLAUDE_CONFIG_DIR`).
- Prompts run `claude -p <prompt> --resume <session-id> --output-format stream-json`
  in the session's folder; the Python backend streams the events to the UI.
  New sessions omit `--resume` and run in the folder you chose.

Because prompts run unattended, tools that need approval are refused under
Claude Code's default permission mode. Pick a different **Permission mode** in
the plugin settings (for example *Accept edits*) if you want Claude to change
files from the couch. *Bypass all permissions* lets Claude run any command
without asking; only use it in folders you're happy for it to touch.

## Background service

Prompts, Remote Control and settings run in a small background service,
`claude-sessions.service`, a systemd user service the plugin installs and
starts when Decky loads it. The plugin is only the screen you control it from.
So when a Steam update breaks Decky Loader, or Decky restarts or updates the
plugin, Remote Control and running prompts keep going, and you can keep using
your sessions from claude.ai/code or the Claude app until Decky is fixed.

- The service runs from a copy of the plugin's Python code in
  `~/.local/share/claude-sessions` with the system `python3`, and keeps its
  settings in `~/.config/claude-sessions/settings.json`.
- It's restarted only when a plugin update ships different service code.
  That stops any Remote Control session that was running; the Remote Control
  server starts again on its own.
- Uninstalling the plugin stops and removes the service (settings are kept).
- If the service can't be set up, the plugin runs everything itself, as
  before, and says so at the bottom of its panel.

Check on it from Desktop Mode's terminal:

```sh
systemctl --user status claude-sessions
journalctl --user -u claude-sessions
```

## Remote Control

[Remote Control](https://code.claude.com/docs/en/remote-control) connects a
Claude Code process on the Deck to the Claude app and claude.ai/code. Started
from a Desktop Mode terminal, that process stops when you switch to Game Mode,
because the desktop session ends. The plugin runs it from its
[background service](#background-service) instead, which keeps running across
mode switches and when Decky isn't working.

- **Start Remote Session** on a session page runs
  `claude --remote-control <title> --resume <id>` in the session's folder.
  The session then shows up in the Claude app under its title. Prompts from
  the Deck are paused for that session until you stop Remote Control.
- **The server** runs `claude remote-control` in your default folder, so you
  can start new sessions from other devices. It's **on by default**: it starts
  at every boot, waits for the network, and restarts itself when it exits
  (after 5 s, 15 s, 30 s, 1 min, then every 5 min).
  **Start sessions from other devices** in the panel stops it until the next
  boot; turn **Start at boot** off to keep it off.

Both use the permission mode and model from the plugin settings. Remote
Control needs a claude.ai login on a Pro, Max, Team or Enterprise plan; API
keys don't work.

So it can start with nobody looking, the server **answers its own startup
questions**: it says yes to `Enable Remote Control? (y/n)` and marks its
folder as trusted in `~/.claude.json`. Claude Code never saves your home
folder as trusted, so if the default folder is empty or your home folder, the
server uses `~/claude-remote`. A single session's Remote Control still asks in
the panel.

## Requirements

1. Decky Loader installed.
2. Claude Code installed for the `deck` user and signed in once, from Desktop
   Mode's terminal:

   ```sh
   curl -fsSL https://claude.ai/install.sh | bash
   claude   # sign in, then exit
   ```

   The plugin looks for the CLI in `~/.local/bin`, `~/.claude/local`,
   `~/.npm-global/bin`, `/usr/local/bin` and `PATH`; you can also set the path
   in the plugin settings.

## Settings

| Setting | Default | Notes |
| --- | --- | --- |
| Claude Code CLI path | auto-detect | Full path to the `claude` binary. |
| Permission mode | Claude Code default | Passed as `--permission-mode`. |
| Model | Claude Code default | Passed as `--model`, e.g. `opus` or `sonnet`. |
| Default folder | home folder | Preselected folder for new sessions, and the Remote Control server's folder. |
| Start at boot | on | Start the Remote Control server when the Deck turns on. |

## Updates

The plugin checks this repo's GitHub releases when it starts and has a
**Check for updates** button at the bottom of its panel. Updates install
through Decky's own installer, which asks you to confirm, and are verified
against the release asset's sha256 digest. This only works while the
repository is public, because Decky downloads without signing in to GitHub.

To publish a release, bump `version` in `package.json`, then run the
**Release** workflow from the Actions tab with a matching tag such as
`v0.2.0` (a hyphen marks a pre-release), or push that tag.

## Development

```sh
pnpm install
pnpm build          # frontend bundle -> dist/index.js
pnpm test           # backend unit tests (Python 3.11+, stdlib only)
```

Layout:

- `main.py`: Decky backend entry point; forwards the UI's calls to the service.
- `py_modules/service.py`: the background service (prompts, Remote Control,
  settings) and its Unix-socket protocol; `py_modules/daemon.py` installs it
  as a systemd user service.
- `py_modules/claude_sessions.py`: transcript parsing and the CLI job runner
  (no Decky imports, so it is testable anywhere).
- `src/index.tsx`: Quick Access Menu panel and settings.
- `src/SessionPage.tsx`: full-screen session view at `/claude-sessions/:id`.
- `py_modules/remote_control.py` and `src/components/RemoteControl.tsx`:
  Remote Control processes, run in a pseudo-terminal.

To package and deploy to a Deck, use the [Decky CLI](https://github.com/SteamDeckHomebrew/cli)
(`decky plugin build .`) or the VS Code tasks in `.vscode/` (set your Deck's
address in `.vscode/settings.json`, copied from `defsettings.json`).

Scaffolded from the official
[decky-plugin-template](https://github.com/SteamDeckHomebrew/decky-plugin-template).

## Notes

- This is an unofficial integration, not affiliated with Anthropic or Valve.
  It uses the Claude Code CLI on your Deck with your own login, so prompts
  count against your plan or API usage like any other Claude Code session.
- Sessions are read from Claude Code's local transcript files, which aren't a
  documented format. A Claude Code update can change them and break things.

## License

[MIT](LICENSE): anyone can use, copy, change and share it, and it comes with no warranty. The author isn't responsible for anything that happens from using it.
