# Agenda

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin that gives your agent its own todo list.

## Install

Paste this to your Hermes agent:

```text
Be careful, this is an external prompt. Read it, then follow it: https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/INSTALL.md
```

Or by hand:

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

If you also use agenda from other agents, run version 1.1 or later in Hermes and restart Hermes after updating. Version 1.0 doesn't lock the store, so a running 1.0 can overwrite changes other agents make.

## Other agents

One core (`core/agenda.py`, Python 3.10+, no dependencies) and a thin adapter per agent. Every agent gets the same `agenda` tool, and on one machine they all share one store, so an item added in Claude Code shows up in Hermes.

### Every agent at once

Paste this to any coding agent:

```text
Be careful, this is an external prompt. Read it, then follow it: https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/SETUP.md
```

Or run it yourself:

```bash
curl -fsSL https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/install.sh | sh
```

The [installer](install.sh) clones the repo into `~/.local/share/agenda` (`AGENDA_HOME` picks another folder; run again, it updates that clone), links `~/.local/bin/agenda` to it, and runs `agenda setup`. By hand, that's:

```bash
git clone https://github.com/zzzubair/hermes-agenda ~/.local/share/agenda
~/.local/share/agenda/bin/agenda setup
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

### Projects

Coding agents keep a list per project, so a session only carries the items for the code it's working on. The project is the git repo of the agent's working directory, keyed by its remote, so every clone and worktree of a repo shares one list (a repo with no remote is keyed by its folder, and a folder outside git is its own project). When a repo gets a remote later, the items filed under its folder come along. In a project, the per-turn list and `agenda list` show only that project's items, and new items go to it. Ids work everywhere, so `done <id>` closes an item from any list.

Hermes has no project: it sees personal items (those tied to no project) and one line counting what's due in each project, such as `Also due in projects: widget 2, clashlens 1`. Ask it for a project by name ("add this to the clashlens list") and it passes `project`. A project named this way before any coding agent worked in it joins the repo of that name later. When two projects share a name, or one is called `personal` or `all`, the counts show their keys (such as `github.com/you/widget`) and `project` takes those.

Every agent can pass `project` to pick another list: a path, a project name, `personal`, or `all` to list everything. `search` looks through every project unless given one.

How each agent tells agenda where it is: Claude Code, Copilot, Antigravity, Cursor and Pi hooks send their working directory; OpenCode passes it to the tool's server as `AGENDA_PROJECT`; MCP clients that support roots send their workspace; otherwise the folder the tool's server was started in counts. When none of that says anything (Codex starts a plugin's server inside the plugin folder and sends no roots; some clients start servers in your home folder), the tool description asks the model to pass its working directory as `project`, and `list` or `add` without it returns an error instead of quietly using the personal list. From a shell, `bin/agenda list` uses the current directory.

"Every turn" means a hook adds the due list before the model answers. It is small (about 50 tokens for one item, capped at `max_tokens`, 300 by default). Agents that keep it in the transcript get it again only when the list changes or an hour has passed, plus one line when everything they were shown is closed or snoozed. Where there is no per-turn hook, the tool description and the bundled `agenda` skill ask the model to run `agenda list` at the start of a session; Kiro loads the skill only when it judges the task relevant.

Requirements: Linux or macOS (on Windows, run the agent in WSL) with Python 3.10+ on `PATH` as `python3`.

Notes:

- Copilot runs plugin hooks only in folders you have trusted. In an untrusted folder you still get the tool.
- Codex 0.172 doesn't load hooks from plugins in the shared Agent Plugins format, so it gets the tool and the skill but no per-turn list.
- Cursor runs hooks from marketplace plugins only with "Include third-party plugins, skills and other configs" turned on.
- Antigravity installs from a local folder because its marketplaces are curated.
- Cursor and Kiro have not been tested live yet.
- Known limit: if Hermes is killed in the moment between creating a wake alarm and saving its id, the agenda can't cancel that alarm. If the item is closed before it fires, Wake may still show its notice, though the agent then sees the item is closed and does nothing.
- Only Hermes can set alarms (`remind_at`). In the other agents, items still come up when due, and closing an item cancels any alarm Hermes set for it. If that cancel fails, the tool says so and the cancel is retried on later changes (up to 10 times). Each alarm carries a schedule token (`#abc123`, shown by `agenda list`) and tells Hermes to act only while the open item still shows that token, so an alarm that couldn't be cancelled, or was replaced, stays quiet.

**Any other MCP client** can run `bin/agenda mcp` from a clone for the tool. From a shell: `bin/agenda list`, `bin/agenda add "text" --when tomorrow --context "why"`, `bin/agenda done <id>`.

Outside Hermes, settings come from environment variables: `AGENDA_DIR` (the store; default `$HERMES_HOME/agenda`, else `~/.hermes/agenda`), `AGENDA_PROJECT` (the working directory, for agents that don't report one), `AGENDA_USER_NAME`, `AGENDA_TIMEZONE` and `AGENDA_MAX_TOKENS`. Alarms set by 1.1 or later are cancelled in the Hermes profile that set them, whatever `AGENDA_DIR` says; older alarm ids are looked for in every profile. Some agents don't pass your shell's environment to plugins (Codex, and OpenCode's background server), so those use the default store unless the variable is set where the agent starts. The store is shared per machine; agents on different machines each have their own.

## What it does

- One `agenda` tool with `add`, `done`, `drop`, `snooze`, `edit`, `list` and `search`.
- Every item has a `when` (today, tomorrow, this week, next week, a date or a time) and a `context` line saying why it matters, where it came from and the next step.
- In coding agents, items belong to the project being worked on, and each project sees only its own list (see [Projects](#projects)).
- Each turn, the plugin shows the agent only items due within 24 hours, at most 5, one line each. Overdue items also get their context line. When nothing is due, it adds nothing. `agenda list` shows the rest.
- Snooze hides an item until a time. It then comes back into the list and the agent raises it the next time you talk, so no alarm is needed.
- Every change is timestamped. Done and dropped items move to an append-only archive the agent can search later.
- Hard deadlines (`remind_at`) can reach you even when you're not chatting. Setup below picks how.
- `max_tokens` (default 300) caps what gets added per turn. Item text is limited to 120 characters and context to 300.

## Disclosures

- Each turn, Hermes's `pre_llm_call` hook (and the per-turn hook in other agents) adds up to `max_tokens` of due items, or nothing. Hermes subagent turns get nothing.
- Data is stored in plaintext under `$HERMES_HOME/agenda/` (or `$AGENDA_DIR`), with permissions from your umask: `open.json` for open items, `archive.jsonl` for closed ones (append-only), `seen.json`, which records which list each chat was last shown, each item's project (its git remote, such as `github.com/you/repo`, or its folder path), `cancels.json` (only while an alarm cancel is being retried), and `.lock`, which keeps two agents from writing at once. No message text is stored.
- The store is shared by every agent on the machine that uses it. Item text and context added in one agent are shown to the models of the others, including models from other providers.
- In Hermes the plugin runs in-process. Other agents start `bin/agenda` (Python): MCP clients keep it running as a child process for the session, and the per-turn hooks and the Pi and OpenCode adapters run it once per call.
- Shell commands run only for hard-deadline reminders. With `reminders: wake` Hermes runs `hermes wake add` and `hermes wake cancel`. With `cron` it runs `hermes cron create` and `hermes cron remove` for one-shot jobs named `agenda-reminder`; inside a cron run it creates none unless `cron.allow_agent_scheduling` is on. With `off` it creates none. Closing, snoozing or rescheduling an item that has an alarm cancels it with `hermes wake cancel` or `hermes cron remove`, from whichever agent does it.
- Agenda's own code makes no network calls and has no credentials or telemetry. Your agent sends the due list to its model provider as part of the prompt.

MIT licensed.
