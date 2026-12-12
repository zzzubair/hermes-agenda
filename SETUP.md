# Set up Agenda

Agenda gives coding agents (Claude Code, Codex, Copilot CLI, OpenCode, Pi, Antigravity, Gemini CLI, Cursor and others) a shared global list and one list per project. This file is the install prompt for a coding agent. For Hermes, use [INSTALL.md](INSTALL.md).

Set up agenda for me on this machine: https://github.com/zzzubair/hermes-agenda

1. Check that `git` and Python 3.10 or later (`python3 --version`) are installed. If not, stop and tell me what's missing.
2. Read the installer before running it: https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/install.sh. Tell me in a line or two what it does.
3. Run it with `--dry-run`, which clones the repo into `~/.local/share/agenda`, links `~/.local/bin/agenda` to it and shows what setup would change, without changing any agent's config:
   `curl -fsSL https://raw.githubusercontent.com/zzzubair/hermes-agenda/main/install.sh | sh -s -- --dry-run`
4. Show me the detected agents and proposed changes. Explain that global tasks, including existing personal items, appear in project sessions by default and may be sent to those agents' model providers. Mention `agenda config show_global off` to hide them. Ask whether to go ahead and whether to leave any agents out.
5. When I say yes, run `<folder>/bin/agenda setup --yes`, where `<folder>` is the one the installer named in its last line ("agenda is in ..."), usually `~/.local/share/agenda`. Add `--agent a,b` if I picked only some. If I opted out of showing global tasks in projects, run `<folder>/bin/agenda config show_global off`. Run `<folder>/bin/agenda doctor` and `<folder>/bin/agenda status` and report the results. If an agent shows `partial` or `problem`, its message says how to fix it.
6. Tell me:
   - to start a new session in each agent, since the tool loads when a session starts;
   - for Codex, to trust the agenda hook when Codex asks the next time it starts;
   - if `~/.local/bin` isn't on my PATH, how to add it, so `agenda` works in a shell;
   - that `agenda update` updates it later, and `agenda uninstall` takes it out of every agent (my items stay).
7. Explain that tasks default to the current project and that I can ask for a global task explicitly. For several machines, point me to [the SSH setup](README.md#using-several-machines). Only connect to another machine if I ask.
8. In a new session, I can ask the agent to add a test item due today, list it and drop it.
