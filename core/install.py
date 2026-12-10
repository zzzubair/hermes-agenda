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
from urllib.parse import unquote
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agenda"
OURS = re.compile(r"""bin/agenda['"]?\s+hook\s+(?:claude|codex|gemini|agy|copilot|cursor|text)\b""")  # our hooks, wherever the clone lives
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


def _run(*argv, timeout=120, stderr=True):
    """Run an agent's own CLI. Returns (ok, output)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    return r.returncode == 0, (r.stdout + (r.stderr if stderr else "")).strip()


def _must(what, *argv):
    """Run a CLI step that has to work; a SetupError with its output when it doesn't."""
    ok, out = _run(*argv)
    if not ok:
        raise SetupError(f"`{what}` failed: {out[-300:]}")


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


def _mentions(path, *needles):
    """Whether a file we can't parse has anything of agenda's in it."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(n in text for n in (needles or ("bin/agenda",)))


def _local(spec):
    """A local folder named in a config (a path or a file:// URL) as an absolute path, else None."""
    if not isinstance(spec, str):
        return None
    if spec.lower().startswith("file://"):
        rest = spec[7:]
        spec = unquote(rest if rest.startswith("/") else rest[rest.find("/"):] if "/" in rest else "")
    return os.path.normpath(os.path.expanduser(spec)) if spec.startswith(("/", "~")) else None


def _clones_file():
    return _backup_dir().parent / "clones"


def _remember():
    """Note where this clone lives, so a later setup can tell its own leftovers after a move."""
    f, known = _clones_file(), _clones()
    if str(ROOT) not in known:
        with contextlib.suppress(OSError):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("".join(f"{c}\n" for c in [*known, str(ROOT)]), encoding="utf-8")


def _clones():
    try:
        return [l for l in _clones_file().read_text(encoding="utf-8").splitlines() if l.strip()]
    except (OSError, ValueError):
        return []


def _was_ours(path):
    """A folder that's gone and was a clone of this plugin: setup wired it once, or it has the
    repo's name. Only such a leftover is replaced or removed without the user asking."""
    path = str(path)
    return bool(path) and not os.path.exists(path) and (path in _clones() or Path(path).name in ("agenda", "hermes-agenda"))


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
    d = real.parent
    while not d.exists() and d != d.parent:
        d = d.parent
    if not os.access(d, os.W_OK | os.X_OK):
        raise SetupError(f"can't write {_short(path)}: its folder is read-only; left as is")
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
    """(event, group, entry) for each of our hook entries, in both shapes: grouped ({"hooks": [...]},
    as Claude Code, Codex and Gemini use; group is what holds the entry) and flat (Cursor; group is
    the entry). Anything of another shape is skipped."""
    hooks = data.get("hooks")
    for event, groups in (hooks.items() if isinstance(hooks, dict) else ()):
        for g in groups if isinstance(groups, list) else ():
            inner = g["hooks"] if isinstance(g, dict) and isinstance(g.get("hooks"), list) else []
            for h in [g, *inner]:
                if _is_ours(h):
                    yield event, g, h


def _right(g, h, group):
    """An entry of ours that needs no change: what setup writes, give or take settings the user put
    in front of the command (`AGENDA_DIR=... bin/agenda hook claude`)."""
    std = (group.get("hooks") or [group])[0]

    def rest(d, skip):
        return {k: v for k, v in d.items() if k != skip}
    if (std is group) != (h is g):  # flat where grouped belongs, or the other way round
        return False
    if std is not group and rest(g, "hooks") != rest(group, "hooks"):
        return False
    if rest(h, "command") != rest(std, "command"):
        return False
    try:
        have, want = shlex.split(h["command"]), shlex.split(std["command"])
    except ValueError:
        return False
    n = len(have) - len(want)
    return n >= 0 and have[n:] == want and all(re.match(r"^[A-Za-z_]\w*=", t) for t in have[:n])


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
    """Put our hook under `event`. Returns False when it's already there as setup writes it; one
    that is stale, broken, misplaced or doubled is replaced."""
    hooks = data.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise SetupError(f"`hooks` in {_short(path)} isn't an object; left as is")
    if hooks and event in hooks and not isinstance(hooks[event], list):
        raise SetupError(f"`hooks.{event}` in {_short(path)} isn't a list; left as is")
    mine = list(_our_hooks(data))
    if len(mine) == 1 and mine[0][0] == event and _right(mine[0][1], mine[0][2], group):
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


def _hook_ok(data, event, group):
    """ok when our hook is there as setup writes it, None when there's none, else what's wrong."""
    mine = list(_our_hooks(data))
    if not mine:
        return None
    if len(mine) > 1:
        return f"there {len(mine)} times: run setup again"
    ev, g, h = mine[0]
    path = _hook_bin(h["command"])
    if not path or not Path(path).exists():
        return f"points at {path or h['command']}, which is gone: run setup again"
    if ev != event:
        return f"under {ev}, not {event}: run setup again"
    return "ok" if _right(g, h, group) else "not as setup writes it: run setup again"


def _server_state(cmd, args):
    """An `agenda` MCP server by its command: ok, FOREIGN (someone else's) or gone. Ours runs
    <clone>/bin/agenda with the one argument `mcp`; a `bin/agenda` with no agenda core beside it
    (/usr/local/bin/agenda, say) is another program."""
    if not isinstance(cmd, str) or not cmd.endswith("bin/agenda") or args != ["mcp"]:
        return FOREIGN
    p = Path(cmd)
    if p.exists():
        return "ok" if (p.parent.parent / "core" / "agenda.py").is_file() else FOREIGN
    return f"points at {cmd}, which is gone: run setup again"


def _mcp_ok(servers):
    if not isinstance(servers, dict) or "agenda" not in servers:
        return None
    s = servers["agenda"]
    return _server_state(s.get("command"), s.get("args")) if isinstance(s, dict) else FOREIGN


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
        mine = servers.get("agenda")
        entry = {**mine, **self.server()} if isinstance(mine, dict) else self.server()  # their own keys (env) stay
        changed = entry != mine
        servers["agenda"] = entry
        hooked = bool(self.hook) and self._add_hook(hd, hf)
        todo = [f for f, c in ((hf, hd is not data and hooked), (mf, changed or (hd is data and hooked))) if c]
        for f in todo:
            _writable(f)
        for f in todo:
            _write(f, hd if f == hf and hd is not data else data)
        return []

    def _add_hook(self, data, path):
        return _set_hook(data, path, *self.hook)

    def _files(self):
        return list(dict.fromkeys([self.mcp_file()] + ([self.hook_file()] if self.hook else [])))

    def _parts(self):
        parts = {"server": _mcp_ok(_read(self.mcp_file()).get(self.mcp_key))}
        if self.hook:
            parts["hook"] = _hook_ok(_read(self.hook_file()), *self.hook)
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
    EVENT = "UserPromptSubmit"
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
        except SetupError:
            return False
        try:
            enabled = _obj(_read(self.settings()).get("enabledPlugins")).get(PLUGIN)
        except SetupError:
            enabled = None  # settings we can't read don't switch a plugin off
        user = isinstance(entries, list) and any(isinstance(e, dict) and e.get("scope", "user") == "user" for e in entries)
        return user and enabled is not False

    def _servers(self):
        return _read(self.mcp_config()).get("mcpServers")

    def _parts(self):
        return {"hook": _hook_ok(_read(self.settings()), self.EVENT, self.HOOK), "server": _mcp_ok(self._servers())}

    def found(self):
        return bool(shutil.which("claude")) or self.dir().exists()

    def plan(self):
        if self.plugin():
            return ["nothing: already installed as a plugin"]
        return [f"add a {self.EVENT} hook to {_short(self.settings())}", "`claude mcp add -s user agenda`"]

    def install(self):
        if self.plugin():
            return ["already installed as a plugin, left as is"]
        f = self.settings()
        data, state = _read(f), _mcp_ok(self._servers())
        if state == FOREIGN:
            raise _in_the_way("Claude Code")
        if _set_hook(data, f, self.EVENT, self.HOOK):
            _write(f, data)
        if state == "ok" and _obj(self._servers())["agenda"].get("command") == str(BIN):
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
            if plugin:
                return "wired", "as a plugin"
            return ("problem", str(e)) if _mentions(self.settings()) or _mentions(self.mcp_config()) else ("off", "")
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
        f = self.settings()
        if f.exists():
            data = _read(f)
            if _strip_hooks(data):
                _write(f, data)
        if _mcp_ok(self._servers()) not in (None, FOREIGN):
            if not shutil.which("claude"):
                raise SetupError("hook removed; the `claude` CLI isn't on PATH, so remove the server with `claude mcp remove -s user agenda`")
            _must("claude mcp remove", "claude", "mcp", "remove", "-s", "user", "agenda")
        return []


class Codex(Agent):
    """Codex loads no hooks from plugins, but does load its own hooks.json: that's what gives it the
    per-turn list. Its user-config MCP servers start in the project folder, so the tool knows it."""
    id, name, shows = "codex", "Codex", "every turn"
    EVENT = "UserPromptSubmit"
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
        m = re.search(r'^[ \t]*\[plugins\.["\']' + re.escape(PLUGIN) + r'["\']\][^\n]*\n(?:(?![ \t]*\[).*\n)*?\s*enabled\s*=\s*true',
                      text + "\n", re.M)
        return bool(m)

    def entry(self):
        """The `agenda` MCP server in config.toml as (command, args), or None when there's none.
        One written in a way the 3.10 fallback can't read comes back as ("", []): not ours to touch."""
        data, text = self.config()
        if data is not None:
            servers = _obj(data.get("mcp_servers"))
            if "agenda" not in servers:
                return None
            s = _obj(servers["agenda"])
            return (s.get("command") if isinstance(s.get("command"), str) else ""), s.get("args", [])
        m = re.search(r'^[ \t]*\[mcp_servers\.(?:agenda|"agenda"|\'agenda\')\][^\n]*\n((?:(?![ \t]*\[).*\n?)*)', text, re.M)
        if not m:
            odd = re.search(r'^[ \t]*(?:mcp_servers\.)?["\']?agenda["\']?(?:\.\w+)?\s*=', text, re.M) and "mcp_servers" in text
            return ("", []) if odd else None
        c = re.search(r'^\s*command\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', m[1], re.M)
        a = re.search(r'^\s*args\s*=\s*\[(.*?)\]', m[1], re.M | re.S)
        return ((c[1] or c[2] or "") if c else ""), (re.findall(r'"([^"]*)"|\'([^\']*)\'', a[1]) if a else [])

    def server(self):
        e = self.entry()
        if e is None:
            return None
        args = [x if isinstance(x, str) else (x[0] or x[1]) for x in e[1]] if isinstance(e[1], list) else e[1]
        return _server_state(e[0], args)

    def _parts(self):
        return {"hook": _hook_ok(_read(self.hooks()), self.EVENT, self.HOOK), "server": self.server()}

    def found(self):
        return bool(shutil.which("codex")) or self.dir().exists()

    def plan(self):
        steps = [f"add a {self.EVENT} hook to {_short(self.hooks())}"]
        steps.append("nothing for the tool: the agenda plugin provides it" if self.plugin() else "`codex mcp add agenda`")
        return steps

    def install(self):
        f = self.hooks()
        data, plugin, state, entry = _read(f), self.plugin(), self.server(), self.entry()
        if not plugin and state == FOREIGN:
            raise _in_the_way("Codex")
        if _set_hook(data, f, self.EVENT, self.HOOK):
            _write(f, data)
        trust = "start Codex once and trust the agenda hook when it asks (until then `codex exec` skips it)"
        if plugin:
            return ["the tool comes from the agenda plugin", trust]
        if state == "ok" and entry[0] == str(BIN):
            return [trust]
        if not shutil.which("codex"):
            return [f"hook added; the `codex` CLI isn't on PATH, so add the server with `codex mcp add agenda -- {shlex.quote(str(BIN))} mcp`"]
        if state is not None:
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
            if parts["server"] not in (None, FOREIGN):
                return "problem", "both the agenda plugin and setup's `agenda` MCP server: two copies of the tool; run `codex mcp remove agenda`"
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
                raise SetupError("hook removed; the `codex` CLI isn't on PATH, so remove the server with `codex mcp remove agenda`")
            _must("codex mcp remove", "codex", "mcp", "remove", "agenda")
        return ["the agenda plugin (from Codex's plugin manager) still gives it the tool"] if self.plugin() else []


class Copilot(Agent):
    """Copilot loads a plugin from a local marketplace live, so `git pull` updates it. Its marketplace
    is called hermes-agenda wherever it comes from: this clone, another folder, or GitHub."""
    id, name, shows = "copilot", "GitHub Copilot CLI", "every turn, in trusted folders"

    def found(self):
        return bool(shutil.which("copilot"))

    def plan(self):
        return [f"`copilot plugin marketplace add {_short(ROOT)}`", f"`copilot plugin install {PLUGIN}`"]

    def _json(self, *args):
        ok, out = _run("copilot", *args, "--json", timeout=60, stderr=False)
        try:
            data = json.loads(out) if ok else None
        except ValueError:
            data = None
        return data if isinstance(data, list) else None

    def plugin(self):
        """enabled, disabled or None: the agenda plugin as `copilot plugin list` has it."""
        data = self._json("plugin", "list")
        if data is not None:
            for p in data:
                if isinstance(p, dict) and p.get("name") == "agenda" and p.get("marketplace") == "hermes-agenda":
                    return "enabled" if p.get("enabled") else "disabled"
            return None
        ok, out = _run("copilot", "plugin", "list", timeout=60)  # an older CLI: "  • agenda@hermes-agenda (v1.2.0) (enabled)"
        for line in out.splitlines() if ok else []:
            if line.strip().startswith("• " + PLUGIN):
                return "disabled" if "disabled" in line else "enabled"
        return None

    def market(self):
        """Where the hermes-agenda marketplace comes from: a local folder, "other", or None."""
        data = self._json("plugin", "marketplace", "list")
        if data is not None:
            src = next((str(m.get("source", "")) for m in data if isinstance(m, dict) and m.get("name") == "hermes-agenda"), None)
        else:
            ok, out = _run("copilot", "plugin", "marketplace", "list", timeout=60)  # "  • hermes-agenda (Local: /path)"
            m = re.search(r"\bhermes-agenda \((.+?)\)\s*$", out, re.M) if ok else None
            src = m[1] if m else None
        if src is None:
            return None
        return (_local(src[7:].strip()) or "other") if src.startswith("Local: ") else "other"

    def _here(self, market):
        return market not in (None, "other") and os.path.realpath(market) == str(ROOT)

    def _stale(self, market):  # a local marketplace whose folder is gone: a clone of this plugin that moved
        return market not in (None, "other") and not os.path.exists(market)

    def _forget(self):
        """Drop a marketplace whose folder is gone. Copilot can't read it any more, so it refuses a
        plain remove; --force takes the marketplace and the plugin loaded from it."""
        _must("copilot plugin marketplace remove", "copilot", "plugin", "marketplace", "remove", "hermes-agenda", "--force")

    def install(self):
        market, plugin = self.market(), self.plugin()
        if self._stale(market):
            self._forget()
            market, plugin = None, None
        if market is not None and not self._here(market):  # theirs: GitHub, or another clone that's still there
            if plugin == "enabled":
                return ["already installed from another source, left as is"]
            return [f"its hermes-agenda marketplace comes from another source and the plugin is off there; left as is "
                    f"(`copilot plugin install {PLUGIN}` turns it on)"]
        if market is None:
            _must("copilot plugin marketplace add", "copilot", "plugin", "marketplace", "add", str(ROOT))
        if plugin != "enabled":
            ok, out = _run("copilot", "plugin", "install", PLUGIN)
            if not ok:
                ok, _ = _run("copilot", "plugin", "enable", PLUGIN)  # a live plugin that was uninstalled is only disabled
                if not ok:
                    raise SetupError(f"`copilot plugin install` failed: {out[-300:]}")
        return []

    def check(self):
        if not self.found():
            return "off", "`copilot` isn't on PATH"
        market, plugin = self.market(), self.plugin()
        if self._stale(market):
            return "problem", f"points at {market}, which is gone: run setup again"
        if self._here(market):
            return ("wired", "") if plugin == "enabled" else ("partial", "marketplace added, plugin not on: run setup again")
        return ("wired", "from another source") if market and plugin == "enabled" else ("off", "")

    def has(self):
        if not self.found():
            return False
        market = self.market()
        return self._here(market) or self._stale(market)

    def remove(self):
        market = self.market()
        if self._stale(market):
            self._forget()
        elif self._here(market):
            if self.plugin():
                _must("copilot plugin uninstall", "copilot", "plugin", "uninstall", PLUGIN)
            _must("copilot plugin marketplace remove", "copilot", "plugin", "marketplace", "remove", "hermes-agenda")
        return []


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

    def _here(self, entry):
        p = _local(self._spec(entry))
        return bool(p) and os.path.realpath(p) == str(ROOT)

    def _mine(self, entry):
        """A local folder that is this plugin: this clone, another clone, or one that moved away."""
        p = _local(self._spec(entry))
        return bool(p) and (self._here(entry) or Path(p, "adapters", "opencode", "agenda.ts").exists() or _was_ours(p))

    def _other(self, entry):
        s = self._spec(entry)
        return _local(s) is None and "hermes-agenda" in s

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
        if len(mine) == 1 and self._here(mine[0]):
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
        except SetupError as e:  # a file we can't parse (opencode.jsonc with comments): a problem only if we're in it
            return ("problem", str(e)) if _mentions(self.file(), "hermes-agenda", str(ROOT), *_clones()) else ("off", "")
        mine = [e for e in entries if self._mine(e)]
        other = [self._spec(e) for e in entries if self._other(e)]
        if mine and other:
            return "problem", f"listed twice ({self._spec(mine[0])} and {other[0]}): two copies of the tool"
        if len(mine) > 1:
            return "problem", f"listed {len(mine)} times: run setup again"
        if mine:
            p = _local(self._spec(mine[0]))
            if not os.path.exists(p):
                return "problem", f"points at {p}, which is gone: run setup again"
            return ("wired", "") if self._here(mine[0]) else ("wired", f"from {p}")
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
        """User-level packages from `pi list`, as (source, folder, local). It prints a section per
        level; a local source is kept relative to Pi's agent folder, and the folder it resolves to
        is printed beneath only while it exists, so a missing one is worked out here."""
        ok, out = _run("pi", "list", timeout=60)
        base = _env_dir("PI_CODING_AGENT_DIR", _home() / ".pi" / "agent")
        pkgs, user = [], False
        for line in out.splitlines() if ok else []:
            if line and not line[0].isspace():
                user = line.strip().lower().startswith("user")
            elif user and line.startswith("    ") and pkgs and pkgs[-1][1] is None:
                pkgs[-1][1] = line.strip()
            elif user and line.strip():
                pkgs.append([line.strip(), None])
        found = []
        for src, folder in pkgs:
            local = src.startswith(("/", ".", "~"))
            if local and not folder:
                folder = os.path.normpath(os.path.join(base, os.path.expanduser(src)))
            found.append((src, folder or "", local))
        return found

    def _sort(self):
        """(this clone's folder as Pi has it, folders of clones that moved away, other installs)."""
        mine, gone, other = None, [], []
        for src, folder, local in self.packages():
            if local and os.path.realpath(folder) == str(ROOT):
                mine = folder
            elif local and _was_ours(folder):
                gone.append(folder)
            elif "hermes-agenda" in src or (folder and Path(folder, "adapters", "pi", "agenda.ts").exists()):
                other.append(src if not local else folder)
        return mine, gone, other

    def install(self):
        mine, gone, other = self._sort()
        for folder in gone:
            _run("pi", "remove", folder)
        if mine:
            return ["already installed"]
        if other:
            return [f"already installed as {other[0]}, left as is"]
        _must("pi install", "pi", "install", str(ROOT))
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
        for folder in ([mine] if mine else []) + gone:  # Pi matches a local package by the path it was given
            _must("pi remove", "pi", "remove", folder)
        return []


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
        _must("agy plugin install", "agy", "plugin", "install", str(ROOT))
        return []

    def check(self):
        if not self.found():
            return "off", "`agy` isn't on PATH"
        state = self.listed()
        if state is None:
            return "off", ""
        return ("partial", "installed but disabled: `agy plugin enable agenda`") if "disabled" in state else ("wired", "")

    def remove(self):
        _must("agy plugin uninstall", "agy", "plugin", "uninstall", "agenda")
        return []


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
    _remember()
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
