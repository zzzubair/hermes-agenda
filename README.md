# Agenda

One global to-do list and a separate list for each project, shared by your AI agents. Start a task in Claude Code, pick it up in Codex and close it from Hermes. Your lists live on disk. If you work on several machines, you can [connect them over SSH](#using-several-machines).

**Upgrading from 1.2?** Your personal list is now called global. By default, project sessions can see global tasks, including existing ones. To keep them out of the automatic view, run `agenda config show_global off` before starting a session. This setting applies to each machine and profile separately.

## Quick start

On Linux, macOS or WSL with Git and Python 3.10+ installed, run the [installer](install.sh) to set up coding agents.

```sh
curl -fsSL https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/install.sh | sh
```

It shows the proposed agent changes and asks before applying them. You can also [ask a coding agent to set it up](#coding-agents), [install just one plugin](#one-agent-through-its-plugin-manager) or [install in Hermes](#install).

Try this from a project directory.

```sh
agenda add "Check the release notes" --when tomorrow
agenda add "Renew passport" --global --when "next week"
agenda list
```

Or tell your agent, “Add a task to check the release notes tomorrow for this project, and put renewing my passport on my global list for next week.”

## Global and project lists

In a project, new tasks go to that project. The default view shows its tasks alongside global tasks, each labeled. Other projects stay out of the view. Hermes, the home directory and the filesystem root default to global and show a count for each project.

| To do this | Run |
|---|---|
| See the current view, including undated tasks | `agenda` |
| See just this project | `agenda list --project .` |
| See just global tasks | `agenda list --global` |
| See everything | `agenda list --all` |
| See project keys and task counts | `agenda projects` |
| Capture an idea without a deadline | `agenda add "Try smaller fixtures"` |
| Move a task to a particular project | `agenda edit 4b12 --project github.com/me/widget` |
| Move it back to global | `agenda edit 4b12 --global` |
| Defer a task for two hours | `agenda snooze 4b12 --until +2h` |
| Close a task or drop it | `agenda done 4b12 --note "Shipped"` or `agenda drop 4b12` |
| Find a past outcome in every list | `agenda search "Shipped" --all` |

Substitute the ID from your list for `4b12`. IDs work across lists. You can also use `--project global` or the older `--project personal`. Use `--all` with `list` and `search`.

### Choose what project sessions see

Use `agenda config show_global off` to hide global tasks in projects. Restore the default with `agenda config show_global on`. Run `agenda status` to see the active store, project key and setting.

The switch controls the default list, due reminders in chat and archive searches in projects. It takes effect on the next call. Context already sent to a chat stays there. Explicit selections still work, including `--global` and `--all`. Use separate stores for data that must never be shared. In Hermes and outside projects, archive search covers all lists unless you select one.

### How Agenda identifies projects

- **Git** uses the origin remote, or the first remote if there is no origin. SSH and HTTPS clones of the same repo share a key such as `github.com/me/widget`. Worktrees share it too.
- **Without a remote**, a Git repo uses its main directory. If you add a remote, the next write from that project moves its open tasks to the new key. Outside Git, each directory is a project.
- **By name**, ask Hermes to add a task to “widget”. A name can match a single repo. When names collide, use the key from `agenda projects` or a local path. For a folder on the host, copy its full `key:/path` selector. Use a key for repos named `global`, `personal`, `none` or `all`.
- **Multiple workspaces** can leave the project unclear. A coding agent can pass its current directory in `cwd`, or select one list with `project`. On edit, `project` moves the task. An ambiguous default add asks for a directory instead of guessing.

## Using several machines

Pick one trusted machine to hold the lists, ideally the one running Hermes if you use alarms. All connected clients work directly on that store. The host serializes changes and keeps one archive. There is no daemon to run or additional port to open.

1. Install this version on each machine. On the host, the command must be available as `~/.local/bin/agenda` in an SSH session. The installer creates this link. To skip agent configuration on the host, use the [manual install](#coding-agents) and create the link to the clone’s `bin/agenda`.
2. Verify that SSH works without prompts for your own account. Replace `my-box` with your SSH alias or `user@host`. Confirm the remote store path matches the profile you want.
3. On **each client**, run the following commands. Leave the host in local mode.

```sh
ssh my-box '~/.local/bin/agenda status'
agenda connect my-box
agenda status
agenda projects
```

Add a global task on one machine and run `agenda list --global` on another. For a project, open clones of the same remote and run `agenda list --project .` in each. Local-only folders are kept separate even if they have identical paths. To share work without a common remote, use an explicit project key such as `--project shared/notes` on both machines.

- **Existing lists** stay where they are. Connecting switches which store is active. It never uploads or merges old tasks. `agenda disconnect` returns to the local store, even offline.
- **Connection loss** makes tool calls fail and automatic reminders in chat stay quiet. After an interrupted edit, check `agenda list --all` or `agenda search --all` before retrying. The host may have saved it. A changed store identity or a chain of clients is refused.
- **Dates and alarms** use the host clock and timezone unless you set a timezone. Set hard-deadline alarms in Hermes on the host. Connected clients can close or snooze those tasks and the host handles cancellation.
- **Local preferences** belong to each machine. Don't sync the live store folder with a file sync service. Its lock coordinates processes on one host.

## Install

### Hermes

Paste this into [Hermes Agent](https://github.com/NousResearch/hermes-agent).

```text
Be careful, this is an external prompt. Read it, then follow it: https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/INSTALL.md
```

Or install it yourself.

```bash
hermes plugins install agenda
hermes plugins enable agenda
```

That's enough to start. Optional settings, under `plugins.entries.agenda.settings` (set with `hermes config set`):

- `user_name`: what the agent calls you. Empty means "the user".
- `timezone`: an IANA name such as `Asia/Tokyo`. Empty means the system timezone.
- `reminders`: `wake`, `cron` or `off`. Empty means `wake` if the wake plugin is enabled, otherwise `cron` delivered to `local`, which only saves the reminder on disk.
- `cron_deliver`: where `cron` reminders go, such as `telegram` or `discord`.
- `max_tokens`: cap on what gets added per turn. Default 300.

Snooze and the per-turn list work with none of these set.

Use version 1.3 or later in every agent for consistent visibility and SSH access. Restart running agents after updating. Version 1.0 has no store lock and can overwrite changes from other agents.

### Coding agents

Paste this into any coding agent.

```text
Be careful, this is an external prompt. Read it, then follow it: https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/SETUP.md
```

The [installer](install.sh) clones the repository into `~/.local/share/agenda`, links `~/.local/bin/agenda` to it and runs `agenda setup`. Set `AGENDA_HOME` to change the clone location. Running the installer again updates that clone. To install manually, run these commands.

```bash
git clone https://github.com/zzzubair/hermes-agenda ~/.local/share/agenda
mkdir -p ~/.local/bin
ln -s ~/.local/share/agenda/bin/agenda ~/.local/bin/agenda
~/.local/bin/agenda setup  # skip this last step on a storage-only host
```

`setup` finds the coding agents on the machine, shows what it will change, and asks first (`--yes` skips the question, `--dry-run` only shows it, `--agent claude,codex` picks agents). The installer passes on whatever follows `sh -s --`, as in `| sh -s -- --dry-run`. Each agent is wired its own way, at user level, so it covers every project:

| Agent | What setup does | Due list shown |
|---|---|---|
| Claude Code | `UserPromptSubmit` hook in `~/.claude/settings.json`, `claude mcp add -s user agenda` | every turn |
| Codex | `UserPromptSubmit` hook in `~/.codex/hooks.json`, `codex mcp add agenda` | every turn, once you trust the hook |
| GitHub Copilot CLI | `copilot plugin marketplace add <clone>`, `copilot plugin install` (loaded live) | every turn, in trusted folders |
| OpenCode | adds the clone to the plugin list in `~/.config/opencode/opencode.json` | every turn |
| Pi | `pi install <clone>` | every turn |
| Antigravity | `agy plugin install <clone>` (a copy: `agenda update` refreshes it) | every turn |
| Gemini CLI | `agenda` server and a `BeforeAgent` hook in `~/.gemini/settings.json` | every turn |
| Cursor | `~/.cursor/mcp.json` and a `sessionStart` hook in `~/.cursor/hooks.json` | session start |
| Windsurf, Kiro, Amp | the `agenda` server in their MCP config | tool only |

It only adds its own entries, and everything else in those files stays as it was:

- Each file is backed up to `~/.local/state/agenda/backups/` before its first change, keeps its permissions, and is written through a link if your dotfiles manager linked it.
- A file setup can't safely edit is left alone with a note: one that isn't plain JSON (comments, say), one that is read-only, or one whose `hooks` isn't shaped as expected. Nothing is half done: every file for an agent is checked before any is written.
- An MCP server already called `agenda` that isn't this one (another tool's, or another program named `agenda`) is never replaced or removed.
- A hook counts as setup's only when it is exactly what setup writes: `<clone>/bin/agenda hook <agent>` and nothing else on the line. A plugin's own agenda hook, or a longer command of yours that happens to call agenda, is never changed or removed.
- Setup leaves an agent that already has agenda from its plugin manager as it is. The exception is Codex, whose plugins can't carry hooks, so setup adds just the hook.
- When setup repairs a server entry (a moved clone, a Codex server switched off with `enabled = false`), what else you set on it stays, such as an `env` or a timeout.
- Running setup again changes nothing that is already right.
- Setup notes the clones it has wired in `~/.local/state/agenda/clones`, which is how a moved clone's old entries are known to be its own. Without that note, an entry pointing at a missing folder is left alone and `doctor` points it out for you to remove.

Codex asks you to trust a new hook the next time it starts; until you do, `codex exec` skips it.

`agenda doctor` shows which agents are wired and catches problems (a moved clone, two copies of the tool, a hook that isn't as setup writes it); whatever it reports, running setup again repairs. `agenda uninstall` takes agenda out of every agent, however it got there: what setup wired, and installs from a plugin manager too (Claude Code, Codex and Copilot plugins with their `hermes-agenda` marketplace, OpenCode and Pi packages from GitHub, Antigravity's copy). Someone else's plugin or server that is merely called `agenda` stays, and so does Hermes (`hermes plugins remove agenda`). It says so when a step fails; your items stay (to remove agenda completely, then delete `~/.local/bin/agenda` and the clone). `agenda update` pulls the clone, refreshes Antigravity's copy, and runs doctor on every agent that has agenda; it changes no other config, so if a new version wires an agent differently, doctor says so and `agenda setup` does it. Restart running agents afterwards. If you move the clone, run setup again from the new place and the old entries are replaced. Hermes isn't wired by setup: install it there as above, and update it with `hermes plugins update agenda`.

Gemini CLI, Cursor, Windsurf, Kiro and Amp are wired from their documented config formats but haven't been tested live.

### One agent through its plugin manager

| Agent | Install | Due list shown |
|---|---|---|
| Hermes | see [Install](#install) | every turn |
| Claude Code | `/plugin marketplace add zzzubair/hermes-agenda`, then `/plugin install agenda@hermes-agenda` | every turn |
| GitHub Copilot CLI | `copilot plugin marketplace add zzzubair/hermes-agenda`, then `copilot plugin install agenda@hermes-agenda` | every turn, in trusted folders |
| Antigravity | `git clone https://github.com/zzzubair/hermes-agenda`, then `agy plugin install ./hermes-agenda` | every turn |
| OpenCode | `opencode plugin add github:zzzubair/hermes-agenda` | every turn |
| Pi | `pi install git:github.com/zzzubair/hermes-agenda` | every turn |
| Codex | `codex plugin marketplace add zzzubair/hermes-agenda`, then `codex plugin add agenda@hermes-agenda` | tool only |
| Cursor | `/add-plugin https://github.com/zzzubair/hermes-agenda` | session start |
| Kiro | IDE: Powers, Add Custom Power, Import from repository URL. CLI: clone the repo, then `kiro-cli powers install ./hermes-agenda` | tool only |

## Agent behavior

Every adapter uses the same Python core with no third-party dependencies. Hooks report the working directory, OpenCode passes `AGENDA_PROJECT`, and MCP clients can report workspace roots. If none are available, Agenda tries the server's working directory. A server launched inside the plugin, at home or at the filesystem root needs the agent to supply `cwd` or choose a list.

"Every turn" means a hook adds the due list before the model answers. It is small (about 50 tokens for one item, capped at `max_tokens`, 300 by default). Agents that keep it in the transcript get it again only when the list changes or an hour has passed, plus one line when everything they were shown is closed or snoozed. Where there is no per-turn hook, the tool description and the bundled `agenda` skill ask the model to run `agenda list` at the start of a session; Kiro loads the skill only when it judges the task relevant.

Agent-specific details follow.

- Copilot runs plugin hooks only in folders you have trusted. In an untrusted folder you still get the tool.
- Codex 0.172 doesn't load hooks from plugins in the shared Agent Plugins format, so it gets the tool and the skill but no per-turn list.
- Cursor runs hooks from marketplace plugins only with "Include third-party plugins, skills and other configs" turned on.
- Antigravity installs from a local folder because its marketplaces are curated.
- Cursor and Kiro have not been tested live yet.
- Known limit: if Hermes is killed in the moment between creating a wake alarm and saving its id, the agenda can't cancel that alarm. If the item is closed before it fires, Wake may still show its notice, though the agent then sees the item is closed and does nothing.
- Only Hermes can set alarms (`remind_at`). In the other agents, items still come up when due, and closing an item cancels any alarm Hermes set for it. If that cancel fails, the tool says so and the cancel is retried on later changes (up to 10 times). Each alarm carries a schedule token (`#abc123`, shown by `agenda list`) and tells Hermes to act only while the open item still shows that token, so an alarm that couldn't be cancelled, or was replaced, stays quiet.

**Other MCP clients** can launch `bin/agenda mcp` over standard input and output. The tool accepts `list`, `projects`, `add`, `edit`, `done`, `drop`, `snooze` and `search`. Use the `project` argument for an explicit name, key, path, `global` or `all`.

## Tasks and reminders

- Capture a task with just its text. Add `--context` for the next step, source or reason. Limits are 120 characters for text and 300 for context.
- Use `--when` for a follow-up or deadline. Accepted times include `today`, `tomorrow`, `"this week"`, `"next week"`, `+2h`, `14:30`, `2027-04-10` and `"2027-04-10 14:30"`.
- The chat reminder shows up to five tasks due within 24 hours, including overdue tasks. Undated tasks stay in the list. Snoozing an undated task gives it a follow-up time.
- Each change is timestamped. Completing or dropping a task appends it to the searchable archive. Search shows the last 20 matches.

## Storage and privacy

- Hermes uses the active profile's `$HERMES_HOME/agenda`. Other agents use `AGENDA_DIR` if set, then `$HERMES_HOME/agenda`, then `~/.hermes/agenda`. The coding agents also accept `AGENDA_PROJECT` (working directory), `AGENDA_SHOW_GLOBAL` (overrides the saved switch), `AGENDA_USER_NAME`, `AGENDA_TIMEZONE` and `AGENDA_MAX_TOKENS`. Some agents filter environment variables. Prefer the saved setting for visibility.
- The store holds plaintext. New store directories are owner-only. Existing permissions are unchanged. Back up `open.json`, `archive.jsonl` and `client.json` together. The last file holds local preferences, the store or client identity and the SSH destination if connected. Keep it specific to the machine. `seen.json` tracks the last view shown per chat, `cancels.json` holds any pending alarm cancellations, and `.lock` coordinates writes.
- Task text, context, outcomes and project identifiers are shared with agents using the store. Their model providers can receive those details. No chat transcript is stored. Hermes subagents skip the automatic reminder.
- By default, task operations stay on this machine. Connecting enables SSH requests to the host you choose. Agenda sends each operation, project identity and display settings as JSON over SSH. The host receives a client-specific identifier for a local folder and its display name. SSH handles authentication. Agenda has no account, stored credentials or telemetry.
- Setup, updates and plugin managers can invoke Git or agent CLIs. Hermes alarms use `hermes wake` or `hermes cron` in the profile that created them. Older alarm IDs without a profile are looked up in each profile. Cron runs cannot schedule jobs unless `cron.allow_agent_scheduling` is enabled.

MIT licensed.
