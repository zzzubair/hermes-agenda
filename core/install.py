"""`agenda setup`, `agenda doctor` and `agenda uninstall`: wire this clone into every coding agent on
the machine, the way each one takes it.

Each agent is wired the native way: through its own CLI where it has one (plugin install, `mcp add`),
otherwise by adding one entry to its user config file. Nothing else in those files changes: entries
are recognised by their command (`.../bin/agenda hook ...` or `.../bin/agenda mcp`), a file is backed
up before its first change, and a file that isn't plain JSON is left alone with a note. Everything is
user-level, so one setup covers every project; the hooks pass the working directory, so each project
still sees only its own list. Re-run setup after moving the clone; `git pull` is enough otherwise.
Stdlib only.
"""
import json, os, re, shlex, shutil, subprocess, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agenda"
OURS = re.compile(r"""bin/agenda['"]?\s+(hook|mcp)\b""")  # our commands, wherever the clone lives
PLUGIN = "agenda@hermes-agenda"


class SetupError(Exception):
    pass


def _home():
    return Path.home()


def _env_dir(var, default):
    return Path(os.path.expanduser(os.environ[var])) if os.environ.get(var) else default


def _cmd(*args):
    return " ".join([shlex.quote(str(BIN)), *args])


def _run(*argv, timeout=120):
    """Run an agent's own CLI. Returns (ok, output)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, (r.stdout + r.stderr).strip()


def _short(p):
    s, h = str(p), str(_home())
    return "~" + s[len(h):] if s == h or s.startswith(h + os.sep) else s


# ---- JSON config files ----

def _read(path):
    """A config file as a dict; {} when missing. Anything that isn't a JSON object is a SetupError,
    so a file with comments or other content is never rewritten."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise SetupError(f"can't read {_short(path)}: {e.strerror or e}")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise SetupError(f"{_short(path)} isn't plain JSON (comments?); left as is, add the entry by hand")
    if not isinstance(data, dict):
        raise SetupError(f"{_short(path)} isn't a JSON object; left as is")
    return data


def _backup_dir():
    state = _env_dir("XDG_STATE_HOME", _home() / ".local" / "state")
    return state / "agenda" / "backups"


def _write(path, data):
    """Write atomically, keeping a copy of the file as it was before agenda first changed it."""
    if path.exists():
        b = _backup_dir() / (_short(path).lstrip("~").strip(os.sep).replace(os.sep, "__") + ".orig")
        if not b.exists():
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, b)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.agenda.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _is_ours(entry):
    return isinstance(entry, dict) and isinstance(entry.get("command"), str) and bool(OURS.search(entry["command"]))


def _strip_hooks(data):
    """Remove our hook entries from every event, in both shapes: grouped ({"hooks": [...]}, as
    Claude Code, Codex and Gemini use) and flat (Cursor). Returns True if anything was removed."""
    hooks, changed = data.get("hooks"), False
    if not isinstance(hooks, dict):
        return False
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        keep = []
        for g in groups:
            if _is_ours(g):
                changed = True
                continue
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                inner = [h for h in g["hooks"] if not _is_ours(h)]
                if len(inner) != len(g["hooks"]):
                    changed = True
                    if not inner:
                        continue
                    g = {**g, "hooks": inner}
            keep.append(g)
        if keep:
            hooks[event] = keep
        else:
            del hooks[event]
    if not hooks:
        data.pop("hooks", None)
    return changed


def _hook_ok(data):
    """Our hook is there and its command names a bin/agenda that exists."""
    for groups in (data.get("hooks") or {}).values():
        for g in groups if isinstance(groups, list) else []:
            for h in ([g] + (g.get("hooks") if isinstance(g, dict) and isinstance(g.get("hooks"), list) else [])):
                if _is_ours(h):
                    path = shlex.split(h["command"])[0]
                    return "ok" if Path(path).exists() else f"points at {path}, which is gone: run setup again"
    return None


def _mcp_ok(servers):
    s = servers.get("agenda") if isinstance(servers, dict) else None
    if not isinstance(s, dict):
        return None
    cmd = str(s.get("command", ""))
    if not cmd.endswith("bin/agenda"):
        return "an `agenda` server that isn't this one"
    return "ok" if Path(cmd).exists() else f"points at {cmd}, which is gone: run setup again"


# ---- agents ----

class Agent:
    id = name = ""
    shows = ""  # what the model gets: "every turn", "session start", "tool only"
    tested = True

    def found(self):
        return False

    def plan(self):
        return []

    def install(self):
        """Wire the agent. Returns notes; raises SetupError on failure."""
        return []

    def check(self):
        """(state, detail): state is wired, partial, off or problem."""
        return "off", ""

    def remove(self):
        return []


class JsonAgent(Agent):
    """An agent wired by editing its user config: an MCP server entry, and optionally a hook."""
    mcp_key = "mcpServers"
    hook = None  # (event, group) for the hooks file

    def mcp_file(self):
        raise NotImplementedError

    def hook_file(self):
        return None

    def server(self):
        return {"command": str(BIN), "args": ["mcp"]}

    def found(self):
        return self.mcp_file().parent.exists()

    def plan(self):
        steps = [f"add the `agenda` MCP server to {_short(self.mcp_file())}"]
        if self.hook:
            steps.append(f"add a {self.hook[0]} hook to {_short(self.hook_file())}")
        return steps

    def install(self):
        data = _read(self.mcp_file())
        data.setdefault(self.mcp_key, {})
        if not isinstance(data[self.mcp_key], dict):
            raise SetupError(f"{self.mcp_key} in {_short(self.mcp_file())} isn't an object; left as is")
        data[self.mcp_key]["agenda"] = self.server()
        if self.hook and self.hook_file() == self.mcp_file():
            self._add_hook(data)
        _write(self.mcp_file(), data)
        if self.hook and self.hook_file() != self.mcp_file():
            hd = _read(self.hook_file())
            self._add_hook(hd)
            _write(self.hook_file(), hd)
        return []

    def _add_hook(self, data):
        _strip_hooks(data)
        event, group = self.hook
        data.setdefault("hooks", {})
        if not isinstance(data["hooks"], dict):
            raise SetupError(f"`hooks` in {_short(self.hook_file())} isn't an object; left as is")
        data["hooks"].setdefault(event, []).append(group)

    def check(self):
        try:
            servers = _read(self.mcp_file()).get(self.mcp_key)
            hook = _hook_ok(_read(self.hook_file())) if self.hook else "ok"
        except SetupError as e:
            return "problem", str(e)
        mcp = _mcp_ok(servers)
        if mcp == "ok" and hook == "ok":
            return "wired", ""
        if mcp is None and hook is None:
            return "off", ""
        bad = [f"server: {mcp or 'missing'}"] if mcp != "ok" else []
        bad += [f"hook: {hook or 'missing'}"] if hook != "ok" else []
        return "partial" if "gone" not in " ".join(bad) else "problem", "; ".join(bad)

    def remove(self):
        files = {self.mcp_file()} | ({self.hook_file()} if self.hook else set())
        for f in files:
            if not f.exists():
                continue
            data, changed = _read(f), False
            servers = data.get(self.mcp_key)
            if f == self.mcp_file() and isinstance(servers, dict) and _mcp_ok(servers) not in (None, "an `agenda` server that isn't this one"):
                del servers["agenda"]
                changed = True
            changed = _strip_hooks(data) or changed
            if changed:
                _write(f, data)
        return []


class Claude(Agent):
    id, name, shows = "claude", "Claude Code", "every turn"

    def dir(self):
        return _env_dir("CLAUDE_CONFIG_DIR", _home() / ".claude")

    def mcp_config(self):  # where `claude mcp add -s user` keeps servers
        return self.dir() / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else _home() / ".claude.json"

    def plugin(self):
        try:
            data = _read(self.dir() / "plugins" / "installed_plugins.json")
        except SetupError:
            return False
        return any(k.startswith("agenda@") for k in (data.get("plugins") or {}))

    def found(self):
        return bool(shutil.which("claude")) or self.dir().exists()

    def plan(self):
        if self.plugin():
            return ["nothing: already installed as a plugin"]
        return [f"add a UserPromptSubmit hook to {_short(self.dir() / 'settings.json')}",
                "`claude mcp add -s user agenda`"]

    def install(self):
        if self.plugin():
            return ["already installed as a plugin, left as is"]
        f = self.dir() / "settings.json"
        data = _read(f)
        _strip_hooks(data)
        data.setdefault("hooks", {}).setdefault("UserPromptSubmit", []).append(
            {"hooks": [{"type": "command", "command": _cmd("hook", "claude"), "timeout": 10}]})
        _write(f, data)
        if not shutil.which("claude"):
            return ["hook added; the `claude` CLI isn't on PATH, so add the server with "
                    f"`claude mcp add -s user agenda -- {shlex.quote(str(BIN))} mcp`"]
        _run("claude", "mcp", "remove", "-s", "user", "agenda")
        ok, out = _run("claude", "mcp", "add", "-s", "user", "agenda", "--", str(BIN), "mcp")
        if not ok:
            raise SetupError(f"hook added, but `claude mcp add` failed: {out[-300:]}")
        return []

    def check(self):
        if self.plugin():
            return "wired", "as a plugin"
        try:
            hook = _hook_ok(_read(self.dir() / "settings.json"))
            mcp = _mcp_ok(_read(self.mcp_config()).get("mcpServers"))
        except SetupError as e:
            return "problem", str(e)
        if hook == "ok" and mcp == "ok":
            return "wired", ""
        if hook is None and mcp is None:
            return "off", ""
        bad = ([f"hook: {hook or 'missing'}"] if hook != "ok" else []) + ([f"server: {mcp or 'missing'}"] if mcp != "ok" else [])
        return "partial", "; ".join(bad)

    def remove(self):
        notes = []
        f = self.dir() / "settings.json"
        if f.exists():
            data = _read(f)
            if _strip_hooks(data):
                _write(f, data)
        if shutil.which("claude") and _mcp_ok(_read(self.mcp_config()).get("mcpServers")) not in (None, "an `agenda` server that isn't this one"):
            ok, out = _run("claude", "mcp", "remove", "-s", "user", "agenda")
            if not ok:
                notes.append(f"`claude mcp remove` failed: {out[-200:]}")
        if self.plugin():
            notes.append(f"the plugin install stays; remove it with `claude plugin uninstall {PLUGIN}`")
        return notes


class Codex(Agent):
    """Codex loads no hooks from plugins, but does load its own hooks.json: that's what gives it the
    per-turn list. Its user-config MCP servers start in the project folder, so the tool knows it."""
    id, name, shows = "codex", "Codex", "every turn"

    def dir(self):
        return _env_dir("CODEX_HOME", _home() / ".codex")

    def config(self):
        try:
            return (self.dir() / "config.toml").read_text(encoding="utf-8")
        except OSError:
            return ""

    def plugin(self):
        m = re.search(r'^\[plugins\."agenda@[^"]*"\]\s*\n(?:(?!\[).*\n)*?\s*enabled\s*=\s*true', self.config() + "\n", re.M)
        return bool(m)

    def server(self):
        m = re.search(r'^\[mcp_servers\.agenda\]\s*\n((?:(?!\[).*\n?)*)', self.config(), re.M)
        if not m:
            return None
        c = re.search(r'^\s*command\s*=\s*"([^"]*)"', m[1], re.M)
        cmd = c[1] if c else ""
        if not cmd.endswith("bin/agenda"):
            return "an `agenda` server that isn't this one"
        return "ok" if Path(cmd).exists() else f"points at {cmd}, which is gone: run setup again"

    def found(self):
        return bool(shutil.which("codex")) or self.dir().exists()

    def plan(self):
        steps = [f"add a UserPromptSubmit hook to {_short(self.dir() / 'hooks.json')}"]
        steps.append("nothing for the tool: the agenda plugin provides it" if self.plugin() else "`codex mcp add agenda`")
        return steps

    def install(self):
        f = self.dir() / "hooks.json"
        data = _read(f)
        _strip_hooks(data)
        data.setdefault("hooks", {}).setdefault("UserPromptSubmit", []).append(
            {"hooks": [{"type": "command", "command": _cmd("hook", "codex"), "timeout": 10}]})
        _write(f, data)
        trust = "start Codex once and trust the agenda hook when it asks (until then `codex exec` skips it)"
        if self.plugin():
            return ["the tool comes from the agenda plugin", trust]
        if not shutil.which("codex"):
            return [f"hook added; the `codex` CLI isn't on PATH, so add the server with `codex mcp add agenda -- {shlex.quote(str(BIN))} mcp`"]
        if self.server():
            _run("codex", "mcp", "remove", "agenda")
        ok, out = _run("codex", "mcp", "add", "agenda", "--", str(BIN), "mcp")
        if not ok:
            raise SetupError(f"hook added, but `codex mcp add` failed: {out[-300:]}")
        return [trust]

    def check(self):
        try:
            hook = _hook_ok(_read(self.dir() / "hooks.json"))
        except SetupError as e:
            return "problem", str(e)
        mcp = "ok" if self.plugin() and not self.server() else self.server()
        if self.plugin() and self.server():
            return "problem", "both the agenda plugin and an `agenda` MCP server: two copies of the tool; run `codex mcp remove agenda`"
        if hook == "ok" and mcp == "ok":
            return "wired", "tool from the plugin" if self.plugin() else ""
        if hook is None and mcp is None:
            return "off", ""
        bad = ([f"hook: {hook or 'missing'}"] if hook != "ok" else []) + ([f"server: {mcp or 'missing'}"] if mcp != "ok" else [])
        return "partial", "; ".join(bad)

    def remove(self):
        f = self.dir() / "hooks.json"
        if f.exists():
            data = _read(f)
            if _strip_hooks(data):
                _write(f, data)
        if shutil.which("codex") and self.server() not in (None, "an `agenda` server that isn't this one"):
            ok, out = _run("codex", "mcp", "remove", "agenda")
            if not ok:
                return [f"`codex mcp remove` failed: {out[-200:]}"]
        return []


class CliPlugin(Agent):
    """An agent whose plugin manager installs straight from this clone."""
    cli = ""

    def found(self):
        return bool(shutil.which(self.cli))

    def listed(self):
        ok, out = _run(*self.list_cmd(), timeout=60)
        return ok and self.marker() in out

    def check(self):
        if not self.found():
            return "off", f"`{self.cli}` isn't on PATH"
        return ("wired", "") if self.listed() else ("off", "")


class Copilot(CliPlugin):
    """Copilot loads a plugin from a local marketplace live, so `git pull` updates it."""
    id, name, shows, cli = "copilot", "GitHub Copilot CLI", "every turn, in trusted folders", "copilot"

    def plan(self):
        return [f"`copilot plugin marketplace add {_short(ROOT)}`", f"`copilot plugin install {PLUGIN}`"]

    def listed(self):
        ok, out = _run("copilot", "plugin", "list", timeout=60)
        return ok and any(l.strip().startswith("\u2022 agenda@") and "disabled" not in l for l in out.splitlines())

    def ours(self):
        ok, out = _run("copilot", "plugin", "marketplace", "list", timeout=60)
        return ok and f"hermes-agenda (Local: {ROOT})" in out

    def install(self):
        if self.listed():
            return ["already installed"]
        _run("copilot", "plugin", "marketplace", "add", str(ROOT))  # fails harmlessly when already added
        ok, out = _run("copilot", "plugin", "install", PLUGIN)
        if not ok:
            ok, out2 = _run("copilot", "plugin", "enable", PLUGIN)  # a live plugin that was uninstalled is only disabled
            if not ok:
                raise SetupError(f"`copilot plugin install` failed: {out[-300:]}")
        return []

    def remove(self):
        notes = []
        ok, out = _run("copilot", "plugin", "uninstall", PLUGIN)
        if not ok:
            notes.append(f"`copilot plugin uninstall` failed: {out[-200:]}")
        if self.ours():
            _run("copilot", "plugin", "marketplace", "remove", "hermes-agenda")
        return notes


class OpenCode(Agent):
    """`opencode plugin add` takes only npm and git packages, so the clone's path goes into the global
    config's `plugin` list, which accepts local paths and loads them live."""
    id, name, shows = "opencode", "OpenCode", "every turn"

    def file(self):
        d = _env_dir("XDG_CONFIG_HOME", _home() / ".config") / "opencode"
        for name in ("opencode.json", "opencode.jsonc", "config.json"):
            if (d / name).exists():
                return d / name
        return d / "opencode.json"

    def found(self):
        return bool(shutil.which("opencode"))

    def plan(self):
        return [f"add this folder to `plugin` in {_short(self.file())}"]

    def entries(self, data):
        p = data.get("plugin")
        return p if isinstance(p, list) else []

    def install(self):
        f = self.file()
        data = _read(f)
        if "plugin" in data and not isinstance(data["plugin"], list):
            raise SetupError(f"`plugin` in {_short(f)} isn't a list; left as is")
        plugins = [p for p in self.entries(data) if not (isinstance(p, str) and p.rstrip("/").endswith("hermes-agenda") and p.startswith("/"))]
        data["plugin"] = plugins + [str(ROOT)]
        data.setdefault("$schema", "https://opencode.ai/config.json")
        _write(f, data)
        other = [p for p in plugins if isinstance(p, str) and "hermes-agenda" in p]
        return [f"also listed as {other[0]}: two copies; remove one"] if other else []

    def check(self):
        try:
            entries = self.entries(_read(self.file()))
        except SetupError as e:
            return "problem", str(e)
        mine = [p for p in entries if isinstance(p, str) and p.startswith("/") and p.rstrip("/").endswith("hermes-agenda")]
        other = [p for p in entries if isinstance(p, str) and "hermes-agenda" in p and p not in mine]
        if mine and other:
            return "problem", f"listed twice ({mine[0]} and {other[0]}): two copies of the tool"
        if mine:
            return ("wired", "") if Path(mine[0]).exists() else ("problem", f"points at {mine[0]}, which is gone: run setup again")
        return ("wired", f"as {other[0]}") if other else ("off", "")

    def remove(self):
        f = self.file()
        if f.exists():
            data = _read(f)
            keep = [p for p in self.entries(data) if not (isinstance(p, str) and p.startswith("/") and p.rstrip("/").endswith("hermes-agenda"))]
            if keep != self.entries(data):
                data["plugin"] = keep
                if not keep:
                    del data["plugin"]
                _write(f, data)
        return []


class Pi(CliPlugin):
    id, name, shows, cli = "pi", "Pi", "every turn", "pi"

    def plan(self):
        return [f"`pi install {_short(ROOT)}`"]

    def list_cmd(self):
        return ["pi", "list"]

    def marker(self):
        return str(ROOT)

    def install(self):
        if self.listed():
            return ["already installed"]
        ok, out = _run("pi", "install", str(ROOT))
        if not ok:
            raise SetupError(f"`pi install` failed: {out[-300:]}")
        return []

    def remove(self):
        ok, out = _run("pi", "remove", str(ROOT))
        return [] if ok else [f"`pi remove` failed: {out[-200:]}"]


class Antigravity(CliPlugin):
    id, name, shows, cli = "antigravity", "Antigravity", "every turn", "agy"

    def plan(self):
        return [f"`agy plugin install {_short(ROOT)}` (copies the plugin: run setup again after updating)"]

    def list_cmd(self):
        return ["agy", "plugin", "list"]

    def marker(self):
        return "agenda"

    def install(self):
        ok, out = _run("agy", "plugin", "install", str(ROOT))
        if not ok:
            raise SetupError(f"`agy plugin install` failed: {out[-300:]}")
        return []

    def remove(self):
        ok, out = _run("agy", "plugin", "uninstall", "agenda")
        return [] if ok else [f"`agy plugin uninstall` failed: {out[-200:]}"]


class Gemini(JsonAgent):
    id, name, shows, tested = "gemini", "Gemini CLI", "every turn", False
    hook = ("BeforeAgent", {"matcher": "*", "hooks": [{"name": "agenda", "type": "command",
                                                       "command": _cmd("hook", "gemini"), "timeout": 10000}]})

    def mcp_file(self):
        return _home() / ".gemini" / "settings.json"

    hook_file = mcp_file

    def found(self):
        return bool(shutil.which("gemini")) or self.mcp_file().exists()


class Cursor(JsonAgent):
    id, name, shows, tested = "cursor", "Cursor", "session start", False
    hook = ("sessionStart", {"command": _cmd("hook", "cursor")})

    def mcp_file(self):
        return _home() / ".cursor" / "mcp.json"

    def hook_file(self):
        return _home() / ".cursor" / "hooks.json"

    def server(self):
        return {**super().server(), "env": {"AGENDA_PROJECT": "${workspaceFolder}"}}

    def _add_hook(self, data):
        super()._add_hook(data)
        data.setdefault("version", 1)


class Windsurf(JsonAgent):
    id, name, shows, tested = "windsurf", "Windsurf", "tool only", False

    def mcp_file(self):
        return _home() / ".codeium" / "windsurf" / "mcp_config.json"


class Kiro(JsonAgent):
    id, name, shows, tested = "kiro", "Kiro", "tool only", False

    def mcp_file(self):
        return _home() / ".kiro" / "settings" / "mcp.json"

    def found(self):
        return bool(shutil.which("kiro-cli")) or self.mcp_file().parent.parent.exists()


class Amp(JsonAgent):
    id, name, shows, tested = "amp", "Amp", "tool only", False
    mcp_key = "amp.mcpServers"

    def mcp_file(self):
        return _env_dir("XDG_CONFIG_HOME", _home() / ".config") / "amp" / "settings.json"

    def found(self):
        return bool(shutil.which("amp")) or self.mcp_file().parent.exists()


AGENTS = [Claude(), Codex(), Copilot(), OpenCode(), Pi(), Antigravity(), Gemini(), Cursor(), Windsurf(), Kiro(), Amp()]


# ---- commands ----

def _pick(names):
    if not names:
        return [a for a in AGENTS if a.found()], []
    want = [n.strip().lower() for n in names.split(",") if n.strip()]
    known = {a.id: a for a in AGENTS} | {"agy": AGENTS[5]}
    bad = [n for n in want if n not in known]
    return [known[n] for n in dict.fromkeys(want) if n in known], bad


def _where_warning():
    s = str(ROOT)
    if any(p in s for p in ("/plugins/cache/", "/node_modules/", "/.cache/")) or s.startswith(("/tmp/", "/var/folders/")):
        return (f"warning: this copy lives in {s}, which can be cleaned up or replaced; clone the repo somewhere "
                "lasting (such as ~/.local/share/agenda) and run setup from there")
    return ""


def _confirm(prompt, yes):
    if yes:
        return True
    try:
        if not os.isatty(0):
            print("\nnot a terminal: run again with --yes to apply")
            return False
        return input(f"\n{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def setup(agents=None, yes=False, dry_run=False):
    chosen, bad = _pick(agents)
    if bad:
        print(f"agenda setup: unknown agent(s) {', '.join(bad)}; known: {', '.join(a.id for a in AGENTS)}")
        return 2
    print(f"agenda setup: wiring {_short(BIN)} into the agents on this machine")
    if _where_warning():
        print(_where_warning())
    if not chosen:
        print("no supported agents found (--agent NAME to wire one anyway)")
        return 1
    for a in chosen:
        print(f"  {a.id:<12} " + "; ".join(a.plan()) + ("" if a.tested else "  (not tested live)"))
    missing = [a.id for a in AGENTS if a not in chosen]
    if missing and not agents:
        print(f"  not found: {', '.join(missing)}")
    if shutil.which("hermes"):
        print("  hermes       not wired here: `hermes plugins install agenda` then `hermes plugins enable agenda`")
    if dry_run or not _confirm("Apply?", yes):
        return 0
    failed = 0
    for a in chosen:
        try:
            notes = a.install()
            print(f"  {a.id:<12} done" + "".join(f"; {n}" for n in notes))
        except (SetupError, OSError) as e:
            failed += 1
            print(f"  {a.id:<12} failed: {e}")
    if _backup_dir().exists():
        print(f"backups of changed config files: {_short(_backup_dir())}")
    print("check with `agenda doctor`; undo with `agenda uninstall`")
    return 1 if failed else 0


def doctor(agents=None):
    chosen, bad = _pick(agents)
    if bad:
        print(f"agenda doctor: unknown agent(s) {', '.join(bad)}")
        return 2
    problems = 0
    print(f"agenda doctor: {_short(BIN)}")
    if _where_warning():
        print(_where_warning())
        problems += 1
    for a in chosen if agents else [a for a in AGENTS if a.found()]:
        state, detail = a.check()
        problems += state in ("partial", "problem")
        print(f"  {a.id:<12} {state:<8} {a.shows if state == 'wired' else ''}" + (f" ({detail})" if detail else ""))
    return 1 if problems else 0


def uninstall(agents=None, yes=False):
    chosen, bad = _pick(agents)
    if bad:
        print(f"agenda uninstall: unknown agent(s) {', '.join(bad)}")
        return 2
    wired = [a for a in chosen if a.check()[0] != "off"]
    if not wired:
        print("agenda uninstall: nothing to remove")
        return 0
    print("agenda uninstall: removing agenda from " + ", ".join(a.id for a in wired) + " (your items stay in the store)")
    if not _confirm("Remove?", yes):
        return 0
    failed = 0
    for a in wired:
        try:
            notes = a.remove()
            print(f"  {a.id:<12} removed" + "".join(f"; {n}" for n in notes))
        except (SetupError, OSError) as e:
            failed += 1
            print(f"  {a.id:<12} failed: {e}")
    return 1 if failed else 0
