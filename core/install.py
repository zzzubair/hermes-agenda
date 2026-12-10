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
import contextlib, json, os, re, shlex, shutil, stat, subprocess, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agenda"
OURS = re.compile(r"""bin/agenda['"]?\s+(hook|mcp)\b""")  # our commands, wherever the clone lives
PLUGIN = "agenda@hermes-agenda"
FOREIGN = "an `agenda` server that isn't this one"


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
    if path.is_symlink() and not path.exists():
        raise SetupError(f"{_short(path)} is a link to a file that's missing; left as is")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise SetupError(f"can't read {_short(path)}: {getattr(e, 'strerror', None) or e}")
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise SetupError(f"{_short(path)} isn't plain JSON (comments?); left as is, add the entry by hand")
    if not isinstance(data, dict):
        raise SetupError(f"{_short(path)} isn't a JSON object; left as is")
    return data


def _mentions(path):
    """Whether a file we can't parse has anything of agenda's in it."""
    try:
        return "bin/agenda" in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _obj(x):
    return x if isinstance(x, dict) else {}


def _backup_dir():
    state = _env_dir("XDG_STATE_HOME", _home() / ".local" / "state")
    return state / "agenda" / "backups"


def _writable(path):
    """The file a write to `path` lands in (a link's target), or a SetupError when it's read-only."""
    real = Path(os.path.realpath(path))
    if real.exists() and not os.access(real, os.W_OK):
        raise SetupError(f"{_short(path)} is read-only; left as is, add the entry by hand")
    return real


def _write(path, data):
    """Write atomically, keeping a copy of the file as it was before agenda first changed it. A linked
    config (dotfile managers) is written through the link; the file keeps its permissions; a
    read-only file is left alone."""
    real = _writable(path)
    mode = None
    if real.exists():
        mode = stat.S_IMODE(real.stat().st_mode)
        b = _backup_dir() / (_short(path).lstrip("~").strip(os.sep).replace(os.sep, "__") + ".orig")
        if not b.exists():
            b.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(real, b)
    try:
        real.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=f".{real.name}.", suffix=".agenda.tmp")
    except OSError as e:
        raise SetupError(f"can't write {_short(path)}: {e.strerror or e}")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        if mode is None:
            mask = os.umask(0)
            os.umask(mask)
            mode = 0o666 & ~mask
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _is_ours(entry):
    return isinstance(entry, dict) and isinstance(entry.get("command"), str) and bool(OURS.search(entry["command"]))


def _our_hooks(data):
    """(event, entry) for each of our hook entries, in both shapes: grouped ({"hooks": [...]}, as
    Claude Code, Codex and Gemini use) and flat (Cursor). Anything of another shape is skipped."""
    hooks = data.get("hooks")
    for event, groups in (hooks.items() if isinstance(hooks, dict) else ()):
        for g in groups if isinstance(groups, list) else ():
            inner = g["hooks"] if isinstance(g, dict) and isinstance(g.get("hooks"), list) else []
            for h in [g, *inner]:
                if _is_ours(h):
                    yield event, h


def _strip_hooks(data):
    """Remove our hook entries from every event. An event (and `hooks`) goes only when removing ours
    emptied it. Returns True if anything was removed."""
    hooks, changed = data.get("hooks"), False
    if not isinstance(hooks, dict):
        return False
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        keep, hit = [], False
        for g in groups:
            if _is_ours(g):
                hit = True
                continue
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                inner = [h for h in g["hooks"] if not _is_ours(h)]
                if len(inner) != len(g["hooks"]):
                    hit = True
                    if not inner:
                        continue
                    g = {**g, "hooks": inner}
            keep.append(g)
        if hit:
            changed = True
            if keep:
                hooks[event] = keep
            else:
                del hooks[event]
    if changed and not hooks:
        del data["hooks"]
    return changed


def _set_hook(data, path, event, group):
    """Put our hook under `event`. Returns False when it's already there (also with the user's own
    prefix, such as an env var, in front of the command); a stale or misplaced one is replaced."""
    hooks = data.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise SetupError(f"`hooks` in {_short(path)} isn't an object; left as is")
    if hooks and event in hooks and not isinstance(hooks[event], list):
        raise SetupError(f"`hooks.{event}` in {_short(path)} isn't a list; left as is")
    want = (group.get("hooks") or [group])[0]["command"]
    mine = list(_our_hooks(data))
    if len(mine) == 1 and mine[0][0] == event and mine[0][1]["command"].endswith(want):
        return False
    _strip_hooks(data)
    if not isinstance(data.get("hooks"), dict):
        data["hooks"] = {}
    data["hooks"].setdefault(event, []).append(group)
    return True


def _hook_bin(command):
    """The bin/agenda path inside one of our hook commands."""
    try:
        return next((t for t in shlex.split(command) if t.endswith("bin/agenda")), None)
    except ValueError:
        m = re.search(r"(\S*bin/agenda)", command)
        return m[1] if m else None


def _hook_ok(data):
    """Our hook is there and its command names a bin/agenda that exists."""
    for _, h in _our_hooks(data):
        path = _hook_bin(h["command"])
        return "ok" if path and Path(path).exists() else f"points at {path or h['command']}, which is gone: run setup again"
    return None


def _server_state(cmd):
    """An `agenda` MCP server by its command: ok, FOREIGN (someone else's), or gone."""
    cmd = cmd if isinstance(cmd, str) else ""
    if not cmd.endswith("bin/agenda"):
        return FOREIGN
    return "ok" if Path(cmd).exists() else f"points at {cmd}, which is gone: run setup again"


def _mcp_ok(servers):
    if not isinstance(servers, dict) or "agenda" not in servers:
        return None
    s = servers["agenda"]
    return _server_state(s.get("command")) if isinstance(s, dict) else FOREIGN


def _in_the_way(where):
    return SetupError(f"{where} already has an `agenda` MCP server that isn't this one; left as is "
                      "(rename or remove it, then run setup again)")


def _state(parts):
    """(state, detail) from {"hook": ..., "server": ...}, each ok, None (absent) or what's wrong."""
    note = ""
    if parts.get("server") == FOREIGN:  # someone else's server isn't ours to count or to fix
        parts, note = {**parts, "server": None}, "another `agenda` MCP server is in the way"
    if all(v == "ok" for v in parts.values()):
        return "wired", ""
    if all(v is None for v in parts.values()):
        return "off", note
    bad = "; ".join([f"{k}: {v or 'missing'}" for k, v in parts.items() if v != "ok"] + ([note] if note else []))
    return ("problem" if "gone" in bad else "partial"), bad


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

    def has(self):
        """Whether there's anything of agenda's here that `remove` would take out."""
        return self.check()[0] != "off"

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
        mf, hf = self.mcp_file(), (self.hook_file() if self.hook else None)
        data = _read(mf)
        hd = data if hf in (None, mf) else _read(hf)  # everything is read and checked before anything is written
        if data.get(self.mcp_key) is None:
            data[self.mcp_key] = {}
        servers = data[self.mcp_key]
        if not isinstance(servers, dict):
            raise SetupError(f"{self.mcp_key} in {_short(mf)} isn't an object; left as is")
        if _mcp_ok(servers) == FOREIGN:
            raise _in_the_way(_short(mf))
        changed = servers.get("agenda") != self.server()
        servers["agenda"] = self.server()
        hooked = bool(self.hook) and self._add_hook(hd, hf)
        for f in self._files():
            _writable(f)
        if hd is data:
            changed = changed or hooked
        elif hooked:
            _write(hf, hd)
        if changed:
            _write(mf, data)
        return []

    def _add_hook(self, data, path):
        return _set_hook(data, path, *self.hook)

    def _files(self):
        return list(dict.fromkeys([self.mcp_file()] + ([self.hook_file()] if self.hook else [])))

    def _parts(self):
        parts = {"server": _mcp_ok(_read(self.mcp_file()).get(self.mcp_key))}
        if self.hook:
            parts["hook"] = _hook_ok(_read(self.hook_file()))
        return parts

    def check(self):
        try:
            return _state(self._parts())
        except SetupError as e:  # a file we can't parse: a problem only if agenda is in it
            return ("problem", str(e)) if any(_mentions(f) for f in self._files()) else ("off", "")

    def has(self):
        try:
            return any(v not in (None, FOREIGN) for v in self._parts().values())
        except SetupError:
            return any(_mentions(f) for f in self._files())

    def remove(self):
        for f in self._files():
            if not f.exists():
                continue
            data, changed = _read(f), False
            servers = data.get(self.mcp_key)
            if f == self.mcp_file() and _mcp_ok(servers) not in (None, FOREIGN):
                del servers["agenda"]
                changed = True
            changed = _strip_hooks(data) or changed
            if changed:
                _write(f, data)
        return []


class Claude(Agent):
    id, name, shows = "claude", "Claude Code", "every turn"
    HOOK = {"hooks": [{"type": "command", "command": _cmd("hook", "claude"), "timeout": 10}]}

    def dir(self):
        return _env_dir("CLAUDE_CONFIG_DIR", _home() / ".claude")

    def settings(self):
        return self.dir() / "settings.json"

    def mcp_config(self):  # where `claude mcp add -s user` keeps servers
        return self.dir() / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else _home() / ".claude.json"

    def plugin(self):
        """Installed as a plugin at user level and not switched off."""
        try:
            entries = _obj(_read(self.dir() / "plugins" / "installed_plugins.json").get("plugins")).get(PLUGIN)
            enabled = _obj(_read(self.settings()).get("enabledPlugins")).get(PLUGIN)
        except SetupError:
            return False
        user = isinstance(entries, list) and any(isinstance(e, dict) and e.get("scope", "user") == "user" for e in entries)
        return user and enabled is not False

    def _server(self):
        return _obj(_read(self.mcp_config()).get("mcpServers")).get("agenda")

    def _parts(self):
        return {"hook": _hook_ok(_read(self.settings())), "server": _mcp_ok(_read(self.mcp_config()).get("mcpServers"))}

    def found(self):
        return bool(shutil.which("claude")) or self.dir().exists()

    def plan(self):
        if self.plugin():
            return ["nothing: already installed as a plugin"]
        return [f"add a UserPromptSubmit hook to {_short(self.settings())}", "`claude mcp add -s user agenda`"]

    def install(self):
        if self.plugin():
            return ["already installed as a plugin, left as is"]
        f = self.settings()
        data, server = _read(f), self._server()
        state = _mcp_ok({"agenda": server}) if server is not None else None
        if state == FOREIGN:
            raise _in_the_way("Claude Code")
        if _set_hook(data, f, "UserPromptSubmit", self.HOOK):
            _write(f, data)
        if _obj(server).get("command") == str(BIN) and server.get("args") == ["mcp"]:
            return []
        if not shutil.which("claude"):
            return ["hook added; the `claude` CLI isn't on PATH, so add the server with "
                    f"`claude mcp add -s user agenda -- {shlex.quote(str(BIN))} mcp`"]
        if state is not None:
            _run("claude", "mcp", "remove", "-s", "user", "agenda")
        ok, out = _run("claude", "mcp", "add", "-s", "user", "agenda", "--", str(BIN), "mcp")
        if not ok:
            raise SetupError(f"hook added, but `claude mcp add` failed: {out[-300:]}")
        return []

    def check(self):
        plugin = self.plugin()
        try:
            parts = self._parts()
        except SetupError as e:
            return ("wired", "as a plugin") if plugin else ("problem", str(e))
        if plugin:
            if any(v not in (None, FOREIGN) for v in parts.values()):
                return "problem", "both the plugin and setup's hook or server: two copies; run `agenda uninstall --agent claude`"
            return "wired", "as a plugin"
        return _state(parts)

    def has(self):
        try:
            return any(v not in (None, FOREIGN) for v in self._parts().values())
        except SetupError:
            return _mentions(self.settings())

    def remove(self):
        notes = []
        f = self.settings()
        if f.exists():
            data = _read(f)
            if _strip_hooks(data):
                _write(f, data)
        if _mcp_ok(_read(self.mcp_config()).get("mcpServers")) not in (None, FOREIGN):
            if not shutil.which("claude"):
                notes.append("the `claude` CLI isn't on PATH: remove the server with `claude mcp remove -s user agenda`")
            else:
                ok, out = _run("claude", "mcp", "remove", "-s", "user", "agenda")
                if not ok:
                    notes.append(f"`claude mcp remove` failed: {out[-200:]}")
        return notes


class Codex(Agent):
    """Codex loads no hooks from plugins, but does load its own hooks.json: that's what gives it the
    per-turn list. Its user-config MCP servers start in the project folder, so the tool knows it."""
    id, name, shows = "codex", "Codex", "every turn"
    HOOK = {"hooks": [{"type": "command", "command": _cmd("hook", "codex"), "timeout": 10}]}

    def dir(self):
        return _env_dir("CODEX_HOME", _home() / ".codex")

    def hooks(self):
        return self.dir() / "hooks.json"

    def config(self):
        """config.toml as (parsed or None, text). Parsed needs Python 3.11; else the text is searched."""
        try:
            text = (self.dir() / "config.toml").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None, ""
        try:
            import tomllib
            return tomllib.loads(text), text
        except (ImportError, ValueError):
            return None, text

    def plugin(self):
        data, text = self.config()
        if data is not None:
            return _obj(_obj(data.get("plugins")).get(PLUGIN)).get("enabled") is True
        m = re.search(r'^\[plugins\.["\']' + re.escape(PLUGIN) + r'["\']\][^\n]*\n(?:(?!\[).*\n)*?\s*enabled\s*=\s*true',
                      text + "\n", re.M)
        return bool(m)

    def command(self):
        """The command of the `agenda` MCP server in config.toml: a string, "" when it has none, or
        None when there's no such server."""
        data, text = self.config()
        if data is not None:
            servers = _obj(data.get("mcp_servers"))
            if "agenda" not in servers:
                return None
            cmd = _obj(servers["agenda"]).get("command")
            return cmd if isinstance(cmd, str) else ""
        m = re.search(r'^\[mcp_servers\.(?:agenda|"agenda"|\'agenda\')\][^\n]*\n((?:(?!\[).*\n?)*)', text, re.M)
        if not m:
            return None
        c = re.search(r'^\s*command\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', m[1], re.M)
        return (c[1] or c[2] or "") if c else ""

    def server(self):
        cmd = self.command()
        return None if cmd is None else _server_state(cmd)

    def _parts(self):
        return {"hook": _hook_ok(_read(self.hooks())), "server": self.server()}

    def found(self):
        return bool(shutil.which("codex")) or self.dir().exists()

    def plan(self):
        steps = [f"add a UserPromptSubmit hook to {_short(self.hooks())}"]
        steps.append("nothing for the tool: the agenda plugin provides it" if self.plugin() else "`codex mcp add agenda`")
        return steps

    def install(self):
        f = self.hooks()
        data, plugin, cmd = _read(f), self.plugin(), self.command()
        if not plugin and cmd is not None and _server_state(cmd) == FOREIGN:
            raise _in_the_way("Codex")
        if _set_hook(data, f, "UserPromptSubmit", self.HOOK):
            _write(f, data)
        trust = "start Codex once and trust the agenda hook when it asks (until then `codex exec` skips it)"
        if plugin:
            return ["the tool comes from the agenda plugin", trust]
        if cmd == str(BIN):
            return [trust]
        if not shutil.which("codex"):
            return [f"hook added; the `codex` CLI isn't on PATH, so add the server with `codex mcp add agenda -- {shlex.quote(str(BIN))} mcp`"]
        if cmd is not None:
            _run("codex", "mcp", "remove", "agenda")
        ok, out = _run("codex", "mcp", "add", "agenda", "--", str(BIN), "mcp")
        if not ok:
            raise SetupError(f"hook added, but `codex mcp add` failed: {out[-300:]}")
        return [trust]

    def check(self):
        try:
            parts = self._parts()
        except SetupError as e:
            return ("problem", str(e)) if _mentions(self.hooks()) else ("off", "")
        if self.plugin():
            if parts["server"]:
                return "problem", "both the agenda plugin and an `agenda` MCP server: two copies of the tool; run `codex mcp remove agenda`"
            state, detail = _state({"hook": parts["hook"]})
            return (state, "tool from the plugin") if state == "wired" else (
                ("partial", "the plugin gives the tool, but there's no hook: run setup") if state == "off" else (state, detail))
        return _state(parts)

    def has(self):
        try:
            return any(v not in (None, FOREIGN) for v in self._parts().values())
        except SetupError:
            return _mentions(self.hooks())

    def remove(self):
        f = self.hooks()
        if f.exists():
            data = _read(f)
            if _strip_hooks(data):
                _write(f, data)
        if self.server() not in (None, FOREIGN):
            if not shutil.which("codex"):
                return ["the `codex` CLI isn't on PATH: remove the server with `codex mcp remove agenda`"]
            ok, out = _run("codex", "mcp", "remove", "agenda")
            if not ok:
                return [f"`codex mcp remove` failed: {out[-200:]}"]
        return []


def _gone(path):
    """A local source that has moved away: only then is it replaced without asking."""
    return bool(path) and not Path(path).exists()


class Copilot(Agent):
    """Copilot loads a plugin from a local marketplace live, so `git pull` updates it."""
    id, name, shows = "copilot", "GitHub Copilot CLI", "every turn, in trusted folders"

    def found(self):
        return bool(shutil.which("copilot"))

    def plan(self):
        return [f"`copilot plugin marketplace add {_short(ROOT)}`", f"`copilot plugin install {PLUGIN}`"]

    def listed(self):
        ok, out = _run("copilot", "plugin", "list", timeout=60)
        return ok and any(l.strip().startswith("• " + PLUGIN) and "disabled" not in l for l in out.splitlines())

    def market(self):
        """Where Copilot's hermes-agenda marketplace comes from: a local path, "other", or None."""
        ok, out = _run("copilot", "plugin", "marketplace", "list", timeout=60)
        if not ok:
            return None
        m = re.search(r"\bhermes-agenda \(Local: (.+?)\)\s*$", out, re.M)
        return m[1] if m else ("other" if re.search(r"\bhermes-agenda\b", out) else None)

    def _local(self, market):  # a local marketplace: ours to manage (this clone, or one that moved away)
        return market not in (None, "other") and (market == str(ROOT) or _gone(market))

    def install(self):
        listed, market = self.listed(), self.market()
        if market not in (None, "other", str(ROOT)) and _gone(market):
            _run("copilot", "plugin", "uninstall", PLUGIN)
            _run("copilot", "plugin", "marketplace", "remove", "hermes-agenda")
            listed, market = False, None
        if listed:
            return ["already installed" + ("" if market == str(ROOT) else " from another source, left as is")]
        if market is None:
            ok, out = _run("copilot", "plugin", "marketplace", "add", str(ROOT))
            if not ok:
                raise SetupError(f"`copilot plugin marketplace add` failed: {out[-300:]}")
        ok, out = _run("copilot", "plugin", "install", PLUGIN)
        if not ok:
            ok, _ = _run("copilot", "plugin", "enable", PLUGIN)  # a live plugin that was uninstalled is only disabled
            if not ok:
                raise SetupError(f"`copilot plugin install` failed: {out[-300:]}")
        return []

    def check(self):
        if not self.found():
            return "off", "`copilot` isn't on PATH"
        listed, market = self.listed(), self.market()
        if listed:
            if market == str(ROOT):
                return "wired", ""
            if market not in (None, "other") and _gone(market):
                return "problem", f"points at {market}, which is gone: run setup again"
            return "wired", "from another source"
        if self._local(market):
            return "partial", "marketplace added, plugin not installed: run setup again"
        return "off", ""

    def has(self):
        return self.found() and self._local(self.market())

    def remove(self):
        if not self._local(self.market()):
            return []
        notes = []
        if self.listed():
            ok, out = _run("copilot", "plugin", "uninstall", PLUGIN)
            if not ok:
                notes.append(f"`copilot plugin uninstall` failed: {out[-200:]}")
        _run("copilot", "plugin", "marketplace", "remove", "hermes-agenda")
        return notes


class OpenCode(Agent):
    """`opencode plugin add` takes only npm and git packages, so the clone's path goes into the global
    config's plugin list, which accepts local paths and loads them live. OpenCode 2.5 renamed that
    list from `plugin` to `plugins` and still reads both: the one the file has is used."""
    id, name, shows = "opencode", "OpenCode", "every turn"
    KEYS = ("plugin", "plugins")

    def file(self):
        d = _env_dir("XDG_CONFIG_HOME", _home() / ".config") / "opencode"
        for name in ("opencode.json", "opencode.jsonc", "config.json"):
            if (d / name).exists():
                return d / name
        return d / "opencode.json"

    def found(self):
        return bool(shutil.which("opencode"))

    def plan(self):
        return [f"add this folder to the plugin list in {_short(self.file())}"]

    @staticmethod
    def _spec(entry):
        """An entry's package string: "pkg", ["pkg", {options}] or {"package": "pkg"}."""
        if isinstance(entry, list) and entry:
            entry = entry[0]
        if isinstance(entry, dict):
            entry = entry.get("package")
        return entry if isinstance(entry, str) else ""

    @staticmethod
    def _path(spec):
        if spec.startswith("file://"):
            spec = spec[7:]
        return Path(os.path.expanduser(spec)) if spec.startswith(("/", "~")) else None

    def _mine(self, entry):
        """A local folder that is this plugin: this clone, another clone, or one that moved away."""
        p = self._path(self._spec(entry))
        if p is None:
            return False
        if os.path.realpath(p) == str(ROOT) or (p / "adapters" / "opencode" / "agenda.ts").exists():
            return True
        return not p.exists() and p.name in ("agenda", "hermes-agenda")

    def _other(self, entry):
        s = self._spec(entry)
        return self._path(s) is None and "hermes-agenda" in s

    def _lists(self, data):
        for k in self.KEYS:
            if k in data and not isinstance(data[k], list):
                raise SetupError(f"`{k}` in {_short(self.file())} isn't a list; left as is")
        return [e for k in self.KEYS for e in data.get(k, [])]

    def _drop(self, data):
        changed = False
        for k in self.KEYS:
            keep = [e for e in data.get(k, []) if not self._mine(e)]
            if k in data and len(keep) != len(data[k]):
                changed = True
                if keep:
                    data[k] = keep
                else:
                    del data[k]
        return changed

    def install(self):
        f = self.file()
        data = _read(f)
        entries = self._lists(data)
        other = [self._spec(e) for e in entries if self._other(e)]
        if other:
            return [f"already installed as {other[0]}, left as is"]
        mine = [e for e in entries if self._mine(e)]
        if len(mine) == 1 and os.path.realpath(self._path(self._spec(mine[0]))) == str(ROOT):
            return []
        if not data:
            data["$schema"] = "https://opencode.ai/config.json"
        key = "plugins" if "plugins" in data else "plugin"  # before _drop, which may empty and remove it
        self._drop(data)
        data.setdefault(key, []).append(str(ROOT))
        _write(f, data)
        return []

    def check(self):
        try:
            entries = self._lists(_read(self.file()))
        except SetupError as e:
            return ("problem", str(e)) if _mentions(self.file()) or "agenda" in str(e) else ("off", "")
        mine = [self._spec(e) for e in entries if self._mine(e)]
        other = [self._spec(e) for e in entries if self._other(e)]
        if mine and other:
            return "problem", f"listed twice ({mine[0]} and {other[0]}): two copies of the tool"
        if len(mine) > 1:
            return "problem", f"listed {len(mine)} times: run setup again"
        if mine:
            gone = not self._path(mine[0]).exists()
            return ("problem", f"points at {mine[0]}, which is gone: run setup again") if gone else ("wired", "")
        return ("wired", f"as {other[0]}") if other else ("off", "")

    def has(self):
        try:
            return any(self._mine(e) for e in self._lists(_read(self.file())))
        except SetupError:
            return False

    def remove(self):
        f = self.file()
        if f.exists():
            data = _read(f)
            self._lists(data)
            if self._drop(data):
                _write(f, data)
        return []


class Pi(Agent):
    id, name, shows = "pi", "Pi", "every turn"

    def found(self):
        return bool(shutil.which("pi"))

    def plan(self):
        return [f"`pi install {_short(ROOT)}`"]

    def packages(self):
        """User-level packages from `pi list`, as (source, folder) pairs. It prints a section per
        level, and under each source line the folder it resolved to."""
        ok, out = _run("pi", "list", timeout=60)
        pkgs, user = [], False
        for line in out.splitlines() if ok else []:
            if line and not line[0].isspace():
                user = line.strip().lower().startswith("user")
            elif user and line.startswith("    ") and pkgs and pkgs[-1][1] is None:
                pkgs[-1] = (pkgs[-1][0], line.strip())
            elif user and line.strip():
                pkgs.append((line.strip(), None))
        return [(s, d or "") for s, d in pkgs]

    def _sort(self):
        """(this clone's source, sources that moved away, other installs of the plugin)."""
        mine, gone, other = None, [], []
        for src, folder in self.packages():
            if folder == str(ROOT):
                mine = src
            elif not src.startswith(("git:", "npm:", "http")) and _gone(folder):
                if Path(folder).name in ("agenda", "hermes-agenda"):
                    gone.append(src)
            elif "hermes-agenda" in src or (folder and Path(folder, "adapters", "pi", "agenda.ts").exists()):
                other.append(src)
        return mine, gone, other

    def install(self):
        mine, gone, other = self._sort()
        for src in gone:
            _run("pi", "remove", src)
        if mine:
            return ["already installed"]
        if other:
            return [f"already installed as {other[0]}, left as is"]
        ok, out = _run("pi", "install", str(ROOT))
        if not ok:
            raise SetupError(f"`pi install` failed: {out[-300:]}")
        return []

    def check(self):
        if not self.found():
            return "off", "`pi` isn't on PATH"
        mine, gone, other = self._sort()
        if mine and other:
            return "problem", f"installed twice (this folder and {other[0]}): two copies of the tool"
        if mine:
            return "wired", ""
        if gone:
            return "problem", f"points at {gone[0]}, which is gone: run setup again"
        return ("wired", f"as {other[0]}") if other else ("off", "")

    def has(self):
        if not self.found():
            return False
        mine, gone, _ = self._sort()
        return bool(mine or gone)

    def remove(self):
        mine, gone, _ = self._sort()
        notes = []
        for src in ([str(ROOT)] if mine else []) + gone:
            ok, out = _run("pi", "remove", src)
            if not ok:
                notes.append(f"`pi remove` failed: {out[-200:]}")
        return notes


class Antigravity(Agent):
    id, name, shows = "antigravity", "Antigravity", "every turn"

    def found(self):
        return bool(shutil.which("agy"))

    def plan(self):
        return [f"`agy plugin install {_short(ROOT)}` (copies the plugin: run setup again after updating)"]

    def listed(self):
        """`agy plugin list` prints `- agenda (enabled, 1.2.0)`: the state, or None when it's absent."""
        ok, out = _run("agy", "plugin", "list", timeout=60)
        m = re.search(r"^\s*-\s*agenda\s*\(([^)]*)\)", out, re.M) if ok else None
        return m[1] if m else None

    def install(self):
        ok, out = _run("agy", "plugin", "install", str(ROOT))
        if not ok:
            raise SetupError(f"`agy plugin install` failed: {out[-300:]}")
        return []

    def check(self):
        if not self.found():
            return "off", "`agy` isn't on PATH"
        state = self.listed()
        if state is None:
            return "off", ""
        return ("partial", "installed but disabled: `agy plugin enable agenda`") if "disabled" in state else ("wired", "")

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
    """Cursor tells MCP servers its workspace through roots, so the server entry needs no project."""
    id, name, shows, tested = "cursor", "Cursor", "session start", False
    hook = ("sessionStart", {"command": _cmd("hook", "cursor")})

    def mcp_file(self):
        return _home() / ".cursor" / "mcp.json"

    def hook_file(self):
        return _home() / ".cursor" / "hooks.json"

    def _add_hook(self, data, path):
        changed = super()._add_hook(data, path)
        if "version" not in data:
            data["version"] = 1
            changed = True
        return changed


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
ALIASES = {"agy": "antigravity"}


# ---- commands ----

def _pick(names):
    """(agents, unknown names). No --agent means every agent found on the machine."""
    if names is None:
        return [a for a in AGENTS if a.found()], []
    want = [ALIASES.get(n, n) for n in (x.strip().lower() for x in names.split(",")) if n]
    if not want:
        return [], ["(no name given)"]
    known = {a.id: a for a in AGENTS}
    return [known[n] for n in dict.fromkeys(want) if n in known], [n for n in want if n not in known]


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


def _each(agents, act, done):
    """Run one step per agent. One agent's trouble, expected or not, never stops the others."""
    failed = 0
    for a in agents:
        try:
            notes = act(a)
            print(f"  {a.id:<12} {done}" + "".join(f"; {n}" for n in notes))
        except (SetupError, OSError) as e:
            failed += 1
            print(f"  {a.id:<12} failed: {e}")
        except Exception as e:  # a config shape nobody planned for: say so and go on
            failed += 1
            print(f"  {a.id:<12} failed: unexpected {type(e).__name__}: {e}")
    return failed


def _check(a):
    try:
        return a.check()
    except Exception as e:
        return "problem", f"can't check: {type(e).__name__}: {e}"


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
        try:
            plan = "; ".join(a.plan())
        except Exception as e:
            plan = f"can't read its config: {e}"
        print(f"  {a.id:<12} {plan}" + ("" if a.tested else "  (not tested live)"))
    missing = [a.id for a in AGENTS if a not in chosen]
    if missing and not agents:
        print(f"  not found: {', '.join(missing)}")
    if shutil.which("hermes"):
        print("  hermes       not wired here: `hermes plugins install agenda` then `hermes plugins enable agenda`")
    if dry_run or not _confirm("Apply?", yes):
        return 0
    failed = _each(chosen, lambda a: a.install(), "done")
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
    for a in chosen:
        state, detail = _check(a)
        problems += state in ("partial", "problem")
        print(f"  {a.id:<12} {state:<8} {a.shows if state == 'wired' else ''}" + (f" ({detail})" if detail else ""))
    return 1 if problems else 0


def uninstall(agents=None, yes=False):
    chosen, bad = _pick(agents)
    if bad:
        print(f"agenda uninstall: unknown agent(s) {', '.join(bad)}")
        return 2

    def has(a):
        try:
            return a.has()
        except Exception:
            return True  # can't tell: let remove try, and report what it finds

    ours = [a for a in chosen if has(a)]
    if not ours:
        print("agenda uninstall: nothing to remove")
    else:
        print("agenda uninstall: removing agenda from " + ", ".join(a.id for a in ours) + " (your items stay in the store)")
        if not _confirm("Remove?", yes):
            return 0
    failed = _each(ours, lambda a: a.remove(), "removed")
    for a in chosen:  # an install setup didn't make (a plugin manager's) is the user's to remove
        state, detail = _check(a)
        if state == "wired" and not has(a):
            print(f"  {a.id:<12} still installed {detail or 'another way'}: not setup's, so left alone")
    return 1 if failed else 0
