"""`agenda setup`, `agenda doctor` and `agenda uninstall`: wire this clone into every coding agent on
the machine, the way each one takes it.

Each agent is wired the native way: through its own CLI where it has one (plugin install, `mcp add`),
otherwise by adding one entry to its user config file. Nothing else in those files changes: entries
are recognised by their command (`.../bin/agenda hook ...` or `.../bin/agenda mcp`), a file is backed
up before its first change, and a file that isn't plain JSON is left alone with a note. Everything is
user-level, so one setup covers every project. Hooks pass the working directory for the project
view. Re-run setup after moving the clone. Use `agenda update` to refresh installed copies.
Stdlib only.
"""
import contextlib, json, os, re, shlex, shutil, stat, subprocess, sys, tempfile
from urllib.parse import unquote
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agenda"
HOSTS = ("claude", "codex", "gemini", "cursor")  # the agents setup writes a hook for
PLUGIN = "agenda@hermes-agenda"
# a package source that is this plugin's repo (anyone's fork included), as any CLI writes it:
# github:you/hermes-agenda, git:github.com/you/hermes-agenda, https://…/hermes-agenda.git, git@host:you/hermes-agenda#ref
_REPO = re.compile(r"(?:^|[:/])[\w.-]+/hermes-agenda(?:\.git)?/?(?:[#@][^/\s]*)?$", re.I)
FOREIGN = "an `agenda` server that isn't this one"


class SetupError(Exception):
    pass


def _home():
    return Path.home()


def _env_dir(var, default):
    return Path(os.path.expanduser(os.environ[var])) if os.environ.get(var) else default


def _cmd(*args):
    return " ".join([shlex.quote(str(BIN)), *args])


def _run(*argv, timeout=120, stderr=True, cwd=None):
    """Run an agent's own CLI. Returns (ok, output)."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, cwd=cwd)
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
        host, slash, rest = spec[7:].partition("/")
        if host.lower() not in ("", "localhost") or not slash:  # another machine's folder isn't one here
            return None
        spec = unquote("/" + rest)
    return os.path.normpath(os.path.expanduser(spec)) if spec.startswith(("/", "~")) else None


def _clones_file():
    return _backup_dir().parent / "clones"


def _remember():
    """Note where this clone lives, so a later setup can tell its own leftovers after a move.
    False when the note can't be written."""
    f, known = _clones_file(), _clones()
    if str(ROOT) in known:
        return True
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("".join(f"{c}\n" for c in [*known, str(ROOT)]), encoding="utf-8")
    except OSError:
        return False
    return True


def _clones():
    try:
        return [l for l in _clones_file().read_text(encoding="utf-8").splitlines() if l.strip()]
    except (OSError, ValueError):
        return []


def _was_ours(path):
    """A folder that's gone and was a clone of this plugin: setup wired it once, or it has the
    repo's name. Only such a leftover is replaced or removed without the user asking; a missing
    folder that is merely called `agenda` may be anyone's."""
    path = str(path)
    if not path or os.path.exists(path):
        return False
    known = _clones()
    return path in known or str(Path(path).resolve()) in known or Path(path).name == "hermes-agenda"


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


def _write(path, data=None, text=None):
    """Write atomically (`data` as JSON, or `text` as it is), keeping a copy of the file as it was
    before agenda first changed it. A linked config (dotfile managers) is written through the link;
    the file keeps its permissions; a read-only file is left alone."""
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
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n" if text is None else text)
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


def _clone_bin(path):
    """ok when `path` is a clone's bin/agenda (directly or through a link), gone when it was one and
    the clone has moved away, None when it's something else: not absolute, not .../bin/agenda,
    another program of that name (no agenda core beside it, as with /usr/local/bin/agenda), or a
    missing file that setup never wired (another tool's, since removed)."""
    if not isinstance(path, str) or not os.path.isabs(path) or not path.endswith("/bin/agenda"):
        return None
    if not os.path.exists(path):
        there = os.path.realpath(path)  # a link of theirs (~/.local/bin/agenda) still says where the clone was
        there = there if there.endswith("/bin/agenda") else path
        return "gone" if _was_ours(Path(there).parent.parent) else None
    return "ok" if (Path(os.path.realpath(path)).parent.parent / "core" / "agenda.py").is_file() else None


def _this(path):
    return isinstance(path, str) and os.path.realpath(path) == str(BIN)


def _words(command):
    """A hook command as shell words, or None when it is more than one simple command (`;`, `&&`, a
    pipe, a redirect, a second line) or can't be parsed (an open quote)."""
    if not isinstance(command, str) or "\n" in command.strip() or "\r" in command.strip():
        return None
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split, lex.commenters = True, ""
    try:
        words = list(lex)
    except ValueError:
        return None
    return None if any(w and not w.strip("();<>|&") for w in words) else words


def _hook_path(command):
    """The program in a hook command of the shape setup writes: nothing but `<absolute>/bin/agenda
    hook <agent>`, give or take plain `NAME=value` settings in front. None for anything else: a
    plugin manifest's `${ROOT}/bin/agenda`, a longer line with ours inside it, or a line that runs
    something first (`MSG=$(notify) ...`). Whose program it is isn't decided here."""
    t = _words(command)
    while t and re.match(r"^[A-Za-z_]\w*=", t[0]):
        t = t[1:]
    if not t or len(t) != 3 or t[1] != "hook" or t[2] not in HOSTS or not os.path.isabs(t[0]) or not t[0].endswith("/bin/agenda"):
        return None
    quoted = shlex.quote(t[0])  # a path the shell would expand (`/home/$USER/...`) is theirs, not what setup wrote
    if quoted != t[0] and quoted not in command:
        return None
    rest = command.replace(quoted, "", 1)
    return None if "`" in rest or "$(" in rest else t[0]


def _hook_bin(command):
    """The bin/agenda path in a hook command that is setup's: the shape setup writes, running a
    clone of this plugin (or one setup wired that has since moved). Another program called agenda
    is not."""
    path = _hook_path(command)
    return path if path and _clone_bin(path) else None


def _stray_hooks(path):
    """Notes on hooks in a file that have the shape of setup's but run a bin/agenda that is missing
    and that setup has no record of wiring. They're left alone, so they are at least pointed out."""
    try:
        hooks = _read(path).get("hooks")
    except SetupError:
        return []
    found = []
    for groups in (hooks.values() if isinstance(hooks, dict) else ()):
        for g in groups if isinstance(groups, list) else ():
            inner = g["hooks"] if isinstance(g, dict) and isinstance(g.get("hooks"), list) else []
            for h in [g, *inner]:
                p = _hook_path(h.get("command")) if isinstance(h, dict) else None
                if p and not os.path.exists(p) and not _clone_bin(p):
                    found.append(f"a hook in {_short(path)} runs {p}, which is missing")
    return list(dict.fromkeys(found))


def _is_ours(entry):
    return isinstance(entry, dict) and _hook_bin(entry.get("command")) is not None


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
    have, want = _words(h["command"]), shlex.split(std["command"])
    if have is None:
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


def _hook_ok(data, event, group):
    """ok when our hook is there as setup writes it, None when there's none, else what's wrong."""
    mine = list(_our_hooks(data))
    if not mine:
        return None
    if len(mine) > 1:
        return f"there {len(mine)} times: run setup again"
    ev, g, h = mine[0]
    path = _hook_bin(h["command"])
    if not os.path.exists(path):
        return f"points at {path}, which is gone: run setup again"
    if ev != event:
        return f"under {ev}, not {event}: run setup again"
    return "ok" if _right(g, h, group) else "not as setup writes it: run setup again"


def _server_state(cmd, args):
    """An `agenda` MCP server by its command: ok, FOREIGN (someone else's) or gone. Ours runs
    <clone>/bin/agenda with the one argument `mcp`; anything else called agenda is another program."""
    state = _clone_bin(cmd) if args == ["mcp"] else None
    if state is None:
        return FOREIGN
    return "ok" if state == "ok" else f"points at {cmd}, which is gone: run setup again"


def _mcp_ok(servers):
    if not isinstance(servers, dict) or "agenda" not in servers:
        return None
    s = servers["agenda"]
    return _server_state(s.get("command"), s.get("args")) if isinstance(s, dict) else FOREIGN


def _in_the_way(where):
    return SetupError(f"{where} already has an `agenda` MCP server that isn't this one; left as is "
                      "(rename or remove it, then run setup again)")


class _Unread(str):
    """Why a config file couldn't be read, standing in for the part of the wiring it holds."""


def _part(get, *files):
    """One part of an agent's wiring, read on its own, so a file that can't be parsed doesn't hide
    what another file holds. Such a file matters only when agenda is in it."""
    try:
        return get()
    except SetupError as e:
        return _Unread(e) if any(_mentions(f) for f in files) else None


def _unhook(f):
    """Take our hooks out of a hooks file. One that can't be parsed is trouble only when we're in it."""
    try:
        if f.exists():
            data = _read(f)
            if _strip_hooks(data):
                _write(f, data)
    except SetupError:
        if _mentions(f):
            raise


def _all(*steps):
    """Run every step even when one fails, then report the failures together."""
    errors = []
    for step in steps:
        try:
            step()
        except SetupError as e:
            errors.append(str(e))
    if errors:
        raise SetupError("; ".join(errors))


def _has(parts):
    return any(v not in (None, FOREIGN) for v in parts.values())


def _state(parts):
    """(state, detail) from {"hook": ..., "server": ...}, each ok, None (absent) or what's wrong."""
    unread = next((v for v in parts.values() if isinstance(v, _Unread)), None)
    if unread:
        return "problem", str(unread)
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

    def theirs(self):
        """What still gives this agent agenda when nothing of setup's does, for uninstall to mention."""
        return ""

    def strays(self):
        """Notes on broken entries that look like a moved clone's but that setup has no record of
        wiring (the note in ~/.local/state/agenda/clones is gone, or was never written): they are
        never touched, so doctor and uninstall point them out."""
        return []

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
        mine, server = servers.get("agenda"), self.server()
        if isinstance(mine, dict) and _this(mine.get("command")):
            server["command"] = mine["command"]  # this clone, reached through a link of theirs
        entry = {**mine, **server} if isinstance(mine, dict) else server  # their own keys (env) stay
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
        mf = self.mcp_file()
        parts = {"server": _part(lambda: _mcp_ok(_read(mf).get(self.mcp_key)), mf)}
        if self.hook:
            parts["hook"] = _part(lambda: _hook_ok(_read(self.hook_file()), *self.hook), self.hook_file())
        return parts

    def check(self):
        return _state(self._parts())

    def has(self):
        return _has(self._parts())

    def strays(self):
        return _stray_hooks(self.hook_file()) if self.hook else []

    def _clear(self, f):
        try:
            if not f.exists():
                return
            data, changed = _read(f), False
            servers = data.get(self.mcp_key)
            if f == self.mcp_file() and _mcp_ok(servers) not in (None, FOREIGN):
                del servers["agenda"]
                changed = True
            changed = _strip_hooks(data) or changed
            if changed:
                _write(f, data)
        except SetupError:
            if _mentions(f):  # a file we can't parse is trouble only when agenda is in it
                raise

    def remove(self):
        _all(*(lambda f=f: self._clear(f) for f in self._files()))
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
        if not any(scope == "user" for scope, _ in self._installs()):
            return False
        try:
            enabled = _obj(_read(self.settings()).get("enabledPlugins")).get(PLUGIN)
        except SetupError:
            enabled = None  # settings we can't read don't switch a plugin off
        return enabled is not False

    def _entries(self):
        """Installs by Claude Code's plugin manager from the hermes-agenda marketplace, as (id, scope,
        project folder or None, is this plugin), on or off. An agenda entry whose copy is there and
        isn't agenda is someone else's plugin of that name."""
        try:
            plugins = _obj(_read(self.dir() / "plugins" / "installed_plugins.json").get("plugins"))
        except SetupError:
            return []
        found = []
        for pid, entries in plugins.items():
            if not pid.endswith("@hermes-agenda") or not isinstance(entries, list):
                continue
            for e in entries:
                if not isinstance(e, dict):
                    continue
                copy, project = e.get("installPath"), e.get("projectPath")
                ours = pid == PLUGIN and not (isinstance(copy, str) and os.path.isdir(copy)
                                              and not Path(copy, "core", "agenda.py").is_file())
                found.append((pid, str(e.get("scope", "user")), project if isinstance(project, str) else None, ours))
        return found

    def _installs(self):
        """(scope, project folder or None) of each install of this plugin."""
        return [(scope, project) for _, scope, project, ours in self._entries() if ours]

    def _reachable(self, scope, project):
        return scope == "user" or bool(project and os.path.isdir(project))

    def _market(self):
        """The hermes-agenda marketplace is added and holds this plugin: the folder Claude Code keeps
        it in (or reads it from) has the agenda core, or, with neither there to check, it comes from a
        hermes-agenda repo. Someone else's marketplace of that name stays."""
        try:
            m = _obj(_obj(_read(self.dir() / "plugins" / "known_marketplaces.json")).get("hermes-agenda"))
        except SetupError:
            return False
        if not m:
            return False
        src = _obj(m.get("source"))
        folders = [f for f in (m.get("installLocation"), src.get("path")) if isinstance(f, str) and os.path.isdir(f)]
        if folders:
            return any(Path(f, "core", "agenda.py").is_file() for f in folders)
        repo = src.get("repo") or src.get("url")
        return isinstance(repo, str) and bool(_REPO.search(repo.strip()))

    def _unplug(self):
        """Uninstall the plugin at every scope, a project's from its own folder (removing the marketplace
        instead would leave each project's settings naming it), then the marketplace, once nothing else
        is installed from it: removing it uninstalls whatever is."""
        todo = [i for i in self._installs() if self._reachable(*i)]
        if not (todo or self._market()):
            return
        if not shutil.which("claude"):
            raise SetupError(f"the `claude` CLI isn't on PATH, so remove the plugin with `claude plugin uninstall {PLUGIN}`")
        for scope, project in todo:
            ok, out = _run("claude", "plugin", "uninstall", PLUGIN, "-s", scope, cwd=project if scope != "user" else None)
            if not ok:
                raise SetupError(f"`claude plugin uninstall -s {scope}` failed: {out.strip()[-300:]}")
        if self._market() and not self._entries():
            _must("claude plugin marketplace remove", "claude", "plugin", "marketplace", "remove", "hermes-agenda")

    def _servers(self):
        return _read(self.mcp_config()).get("mcpServers")

    def _parts(self):
        return {"hook": _part(lambda: _hook_ok(_read(self.settings()), self.EVENT, self.HOOK), self.settings()),
                "server": _part(lambda: _mcp_ok(self._servers()), self.mcp_config())}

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
        if state == "ok" and _this(_obj(self._servers())["agenda"].get("command")):
            return []
        if not shutil.which("claude"):
            return ["hook added; the `claude` CLI isn't on PATH, so add the server with "
                    f"`claude mcp add -s user agenda -- {shlex.quote(str(BIN))} mcp`"]
        env = []  # `claude mcp add` writes the entry afresh: what they had set on it goes back in
        for k, v in _obj(_obj(_obj(self._servers()).get("agenda")).get("env")).items():
            env += ["-e", f"{k}={v}"] if isinstance(v, str) else []
        if state is not None:
            _run("claude", "mcp", "remove", "-s", "user", "agenda")
        ok, out = _run("claude", "mcp", "add", "-s", "user", "agenda", *env, "--", str(BIN), "mcp")
        if not ok:
            raise SetupError(f"hook added, but `claude mcp add` failed: {out[-300:]}")
        return []

    def check(self):
        parts = self._parts()
        if not self.plugin():
            return _state(parts)
        if not _has(parts):
            return "wired", "as a plugin"
        if any(isinstance(v, _Unread) for v in parts.values()):
            return _state(parts)
        return "problem", "both the plugin and setup's hook or server: two copies; run `agenda uninstall --agent claude`"

    def has(self):
        if _has(self._parts()) or any(self._reachable(*i) for i in self._installs()):
            return True
        # the marketplace alone: removable once nothing else is installed from it
        return self._market() and all(ours and self._reachable(scope, project) for _, scope, project, ours in self._entries())

    def theirs(self):
        lost = [p for s, p in self._installs() if not self._reachable(s, p)]
        other = sorted({pid for pid, *_, ours in self._entries() if not ours})
        notes = []
        if lost:
            where = ', '.join(p or '(unknown)' for p in lost)
            notes.append(f"the agenda plugin is still listed for {where}, which is gone: "
                         + ("harmless, and only removing the hermes-agenda marketplace clears it, which would take the rest with it"
                            if other else "`claude plugin marketplace remove hermes-agenda` clears it"))
        if other:
            notes.append(f"the hermes-agenda marketplace also holds {', '.join(other)}, which isn't this plugin, so it stays")
        return "; ".join(notes)

    def strays(self):
        return _stray_hooks(self.settings())

    def _unserve(self):
        state = self._parts()["server"]
        if isinstance(state, _Unread):
            raise SetupError(str(state))
        if state not in (None, FOREIGN):
            if not shutil.which("claude"):
                raise SetupError("the `claude` CLI isn't on PATH, so remove the server with `claude mcp remove -s user agenda`")
            _must("claude mcp remove", "claude", "mcp", "remove", "-s", "user", "agenda")

    def remove(self):
        _all(lambda: _unhook(self.settings()), self._unserve, self._unplug)
        return []


_TOML_KEY = re.compile(r"""\s*(?:"([^"\\]*)"|'([^']*)'|([A-Za-z0-9_-]+))\s*""")
_TOML_STR = r"""(?:"([^"\\]*)"|'([^']*)')"""


def _toml_key(s):
    """A dotted TOML key (`mcp_servers . "agenda"`) as its parts, or None when it isn't one."""
    parts, i = [], 0
    while True:
        m = _TOML_KEY.match(s, i)
        if not m:
            return None
        parts.append(next(g for g in m.groups() if g is not None))
        i = m.end()
        if i == len(s):
            return parts
        if s[i] != ".":
            return None
        i += 1


def _toml_tables(text):
    """config.toml cut into (table path, header, lines), the top level first. For Pythons without
    tomllib; a header it can't follow has the path None."""
    tables = [([], "", [])]
    for line in text.splitlines():
        t = line.strip()
        if not t.startswith("["):
            tables[-1][2].append(line)
            continue
        path = None  # `[a."b]c"] # note`: the header ends at the first `]` that leaves a key before it and nothing after
        for m in re.finditer(r"\]", t):
            rest = t[m.end():].strip()
            if (not rest or rest.startswith("#")) and _toml_key(t[1:m.start()]) is not None:
                path = _toml_key(t[1:m.start()])
                break
        if path is None and not re.search(r"\]\s*(?:#.*)?$", t):
            tables[-1][2].append(line)  # `["a", "b"],` inside a longer array: not a header at all
        else:
            tables.append((path, line, []))  # [[an.array.of.tables]] and anything stranger: path None
    return tables


def _toml_line(line):
    """(key parts, value text) of a `key = value` line, or (None, "")."""
    k, eq, v = line.partition("=")
    return (_toml_key(k), v) if eq and not k.lstrip().startswith("#") else (None, "")


def _toml_uncomment(text):
    """TOML text without its comments (a # inside a string stays)."""
    out = []
    for line in text.splitlines():
        quote = None
        for i, c in enumerate(line):
            if quote:
                quote = None if c == quote else quote
            elif c in "\"'":
                quote = c
            elif c == "#":
                line = line[:i]
                break
        out.append(line)
    return "\n".join(out)


def _toml_on(inner):
    """Whether the inside of an inline table sets enabled = true."""
    return bool(re.search(r"""(?:^|[\s,])["']?enabled["']?\s*=\s*true\b""", inner))


def _toml_strings(text):
    """The strings of a TOML array of plain strings that starts `text` (it may run over lines and
    carry comments), or None when it holds anything else."""
    out, i, n = [], 0, len(text)
    if not text.lstrip().startswith("["):
        return None
    i = text.index("[") + 1
    while i < n:
        c = text[i]
        if c in " \t\r\n,":
            i += 1
        elif c == "#":
            i = text.find("\n", i) if "\n" in text[i:] else n
        elif c == "]":
            rest = text[i + 1:].split("\n", 1)[0].strip()
            return out if not rest or rest.startswith("#") else None
        else:
            m = re.compile(_TOML_STR).match(text, i)
            if not m:
                return None
            out.append(m[1] if m[1] is not None else m[2])
            i = m.end()
    return None


def _toml_server(text, name="agenda"):
    """The `name` MCP server in a Codex config as (command, args), None when there's none, or
    ("", []) when it's there in a form this reader doesn't follow: not ours to touch."""
    odd, body, sub = ("", []), None, False
    for path, header, lines in _toml_tables(text):
        if path is None:
            if "mcp_servers" in header and name in header:
                return odd
        elif path == ["mcp_servers", name]:
            if body is not None:
                return odd
            body = lines
        elif path[:2] == ["mcp_servers", name]:
            sub = True  # [mcp_servers.agenda.env]
        elif path in ([], ["mcp_servers"]):
            for n, line in enumerate(lines):
                k, v = _toml_line(line)
                k = (path + k) if k else []
                # `mcp_servers = { ... }` may run over lines (TOML 1.1, which Codex reads): if the
                # name shows up anywhere after it, the server may well be in there
                if k[:2] == ["mcp_servers", name] or (k == ["mcp_servers"] and name in "\n".join([v, *lines[n + 1:]])):
                    return odd
    if body is None:
        # "No server" has to be right: a line inside a longer array can pass for a table header and
        # hide what follows, so the name tied to mcp_servers anywhere outside a comment is enough.
        plain = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        tied = re.search(r"""mcp_servers["']?\s*\.\s*["']?%s\b""" % re.escape(name), plain)
        inline = re.search(r"""^\s*["']?mcp_servers["']?\s*=""", plain, re.M)
        return odd if sub or tied or (inline and name in plain[inline.end():]) else None
    cmd = args = None
    for n, line in enumerate(body):
        k, v = _toml_line(line)
        if k == ["command"]:
            m = re.match(r"^\s*%s\s*(?:#.*)?$" % _TOML_STR, v)
            if not m or cmd is not None:
                return odd
            cmd = m[1] if m[1] is not None else m[2]
        elif k == ["args"]:
            got = _toml_strings("\n".join([v, *body[n + 1:]]))
            if got is None or args is not None:
                return odd
            args = got
    return (cmd, args or []) if cmd else odd


def _toml_off(text, name="agenda"):
    """`enabled = false` on the `name` MCP server, where it is written as a table of its own."""
    for path, _, lines in _toml_tables(text):
        if path == ["mcp_servers", name]:
            if any('"""' in line or "'''" in line for line in lines):
                return False  # a string over several lines: what looks like the setting may be inside it
            for line in lines:
                k, v = _toml_line(line)
                if k == ["enabled"] and re.match(r"^\s*false\s*(?:#.*)?$", v):
                    return True
    return False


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
        if self._foreign_copy():
            return False
        data, text = self.config()
        if data is not None:
            return _obj(_obj(data.get("plugins")).get(PLUGIN)).get("enabled") is True
        for path, _, lines in _toml_tables(text):  # as a table, dotted keys or an inline table
            if path in ([], ["plugins"], ["plugins", PLUGIN]):
                for n, line in enumerate(lines):
                    k, v = _toml_line(line)
                    k = (path + k) if k else []
                    if k == ["plugins", PLUGIN, "enabled"]:
                        return bool(re.match(r"^\s*true\s*(?:#.*)?$", v))
                    rest = _toml_uncomment("\n".join([v, *lines[n + 1:]]))  # an inline table may run over lines
                    if k == ["plugins", PLUGIN]:
                        m = re.match(r"\s*\{([^{}]*)\}", rest)
                        return bool(m) and _toml_on(m[1])
                    if k == ["plugins"]:
                        m = re.search(re.escape(PLUGIN) + r"""["']?\s*=\s*\{([^{}]*)\}""", rest)
                        return bool(m) and _toml_on(m[1])
        return False

    def entry(self):
        """The `agenda` MCP server in config.toml as (command, args), or None when there's none.
        One written in a way the 3.10 reader doesn't follow comes back as ("", []): not ours to touch."""
        data, text = self.config()
        if data is None:
            listed = self._listed() if "agenda" in text else (None, False)
            return _toml_server(text) if listed is None else listed[0]
        servers = _obj(data.get("mcp_servers"))
        if "agenda" not in servers:
            return None
        s = _obj(servers["agenda"])
        return (s.get("command") if isinstance(s.get("command"), str) else ""), s.get("args", [])

    def off(self):
        """The `agenda` server is there but switched off (`enabled = false`): Codex doesn't start it."""
        data, text = self.config()
        if data is None:
            listed = self._listed() if "agenda" in text else (None, False)
            return _toml_off(text) if listed is None else listed[1]
        return _obj(_obj(data.get("mcp_servers")).get("agenda")).get("enabled") is False

    def _listed(self):
        """Codex's own reading of a config Python can't parse (no tomllib on 3.10, or TOML newer than
        tomllib knows), from `codex mcp list --json`: (entry as entry() returns it, switched off),
        or None when Codex can't say either."""
        if not shutil.which("codex"):
            return None
        # from the top of the disk: run inside a project, Codex would add that project's own .codex/config.toml
        ok, out = _run("codex", "mcp", "list", "--json", timeout=60, stderr=False, cwd=os.path.abspath(os.sep))
        try:
            data = json.loads(out) if ok else None
        except ValueError:
            data = None
        if not isinstance(data, list):
            return None
        for s in data:
            if isinstance(s, dict) and s.get("name") == "agenda":
                t = _obj(s.get("transport"))
                root, cmd = _obj(t.get("env")).get("PLUGIN_ROOT"), t.get("command")
                kept = os.path.realpath(self.dir() / "plugins") + os.sep  # where Codex keeps the plugins it installed
                # the agenda plugin's own server, not one in the config: Codex's copy of this plugin, running itself
                if isinstance(root, str) and isinstance(cmd, str) and os.path.realpath(root).startswith(kept) \
                        and Path(root, "core", "agenda.py").is_file() \
                        and os.path.realpath(cmd) == os.path.realpath(Path(root, "bin", "agenda")):
                    return None, False
                if t.get("type") != "stdio" or not isinstance(cmd, str):
                    return ("", []), False
                return (cmd, t.get("args")), s.get("enabled") is False
        return None, False

    def _retouch(self, texts, want, good):
        """Change config.toml by hand, where `codex mcp add` would write the entry afresh and drop what
        else it holds (an env, a timeout). `texts(text)` gives candidate new texts; one is kept only
        when the file then reads exactly as before but for `want` (or, where Python can't parse it,
        when `good()` holds afterwards). True when one was kept; otherwise the file is as it was."""
        f = self.dir() / "config.toml"
        data, text = self.config()
        if data is not None:
            import copy, tomllib
            goal = copy.deepcopy(data)
            want(goal["mcp_servers"]["agenda"])
            for t in texts(text):
                try:
                    same = tomllib.loads(t) == goal
                except ValueError:
                    same = False
                if same:
                    _write(f, text=t)
                    return True
            return False
        tried = False
        for t in texts(text):
            _write(f, text=t)
            tried = True
            if good():
                return True
        if tried:
            _write(f, text=text)
        return False

    def _repoint(self, old):
        """A clone that moved: put this one's path where the old one stood."""
        new = json.dumps(str(BIN), ensure_ascii=False)

        def texts(text):
            for q in (json.dumps(old, ensure_ascii=False), f"'{old}'"):
                for m in re.finditer(re.escape(q), text):
                    yield text[:m.start()] + new + text[m.end():]

        def good():
            e = self.entry()
            return bool(e) and _server_state(*e) == "ok" and _this(e[0])
        return self._retouch(texts, lambda s: s.__setitem__("command", str(BIN)), good)

    def _switch_on(self):
        def texts(text):
            for m in re.finditer(r"""(\benabled["']?\s*=\s*)false\b""", text):  # whichever of these is the server's
                yield text[:m.start()] + m[1] + "true" + text[m.end():]
        return self._retouch(texts, lambda s: s.__setitem__("enabled", True), lambda: not self.off())

    def server(self):
        e = self.entry()
        return None if e is None else _server_state(*e)

    def _parts(self):
        return {"hook": _part(lambda: _hook_ok(_read(self.hooks()), self.EVENT, self.HOOK), self.hooks()), "server": self.server()}

    def found(self):
        return bool(shutil.which("codex")) or self.dir().exists()

    def plan(self):
        steps = [f"add a {self.EVENT} hook to {_short(self.hooks())}"]
        if self.plugin():
            steps.append("nothing for the tool: the agenda plugin provides it")
        elif self.server() in (None, FOREIGN):
            steps.append("`codex mcp add agenda`")
        else:
            steps += [] if _this(self.entry()[0]) else [f"point the `agenda` server in {_short(self.dir() / 'config.toml')} at this clone"]
            steps += [f"switch the `agenda` server back on in {_short(self.dir() / 'config.toml')}"] if self.off() else []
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
        if state is not None and (_this(entry[0]) or self._repoint(entry[0])):  # what else the entry holds stays
            if self.off() and not self._switch_on():
                raise SetupError(f"hook added, but the `agenda` server is switched off in {_short(self.dir() / 'config.toml')} "
                                 "(`enabled = false`): switch it on there")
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
        parts = self._parts()
        if self.plugin():
            if parts["server"] not in (None, FOREIGN):
                return "problem", "both the agenda plugin and setup's `agenda` MCP server: two copies of the tool; run `codex mcp remove agenda`"
            state, detail = _state({"hook": parts["hook"]})
            return (state, "tool from the plugin") if state == "wired" else (
                ("partial", "the plugin gives the tool, but there's no hook: run setup") if state == "off" else (state, detail))
        state, detail = _state(parts)
        if state == "wired" and self.off():
            return "partial", f"the `agenda` server is switched off (`enabled = false` in {_short(self.dir() / 'config.toml')}): run setup again"
        return state, detail

    def _foreign_copy(self):
        """Codex's copy of an `agenda@hermes-agenda` plugin is there and isn't agenda: someone else's."""
        cache = self.dir() / "plugins" / "cache" / "hermes-agenda" / "agenda"
        return cache.is_dir() and not any(Path(v, "core", "agenda.py").is_file() for v in cache.iterdir())

    def _installs(self):
        """(this plugin is installed, its hermes-agenda marketplace can go, others), on or off, as
        Codex lists them (from config.toml when Codex can't say). others: what else is from that
        marketplace, or the reason it isn't this plugin's, which keeps the marketplace."""
        def ask(*args):
            ok, out = _run("codex", *args, "--json", timeout=60, stderr=False, cwd=os.path.abspath(os.sep))
            try:
                return json.loads(out) if ok else None
            except ValueError:
                return None
        text = self.config()[1]
        listed = shutil.which("codex")
        plugins = _obj(ask("plugin", "list")).get("installed") if listed else None
        markets = _obj(ask("plugin", "marketplace", "list")).get("marketplaces") if listed else None
        ids = [p.get("pluginId") for p in plugins if isinstance(p, dict)] if isinstance(plugins, list) \
            else ([PLUGIN] if PLUGIN in text else [])
        plugin = PLUGIN in ids and not self._foreign_copy()
        others = [i for i in ids if isinstance(i, str) and i.endswith("@hermes-agenda") and i != PLUGIN]
        if PLUGIN in ids and not plugin:
            others.append(f"{PLUGIN}, which isn't this plugin")
        if isinstance(markets, list):
            m = next((m for m in markets if isinstance(m, dict) and m.get("name") == "hermes-agenda"), None)
            root = m.get("root") if m else None
            if m and isinstance(root, str) and os.path.isdir(root) and not Path(root, "core", "agenda.py").is_file():
                others.append(f"the hermes-agenda marketplace at {root}, which isn't this plugin's")
            market = m is not None
        else:
            market = "hermes-agenda" in text
        return plugin, market and not others, others

    def _unplug(self):
        plugin, market, _ = self._installs()
        if not (plugin or market):
            return
        if not shutil.which("codex"):
            raise SetupError(f"the `codex` CLI isn't on PATH, so remove the plugin with `codex plugin remove {PLUGIN}`")
        if plugin:
            _must("codex plugin remove", "codex", "plugin", "remove", PLUGIN)
        if market:
            _must("codex plugin marketplace remove", "codex", "plugin", "marketplace", "remove", "hermes-agenda")

    def has(self):
        plugin, market, _ = self._installs()
        return _has(self._parts()) or plugin or market

    def theirs(self):
        others = self._installs()[2] if shutil.which("codex") else []
        return f"left as is: {', '.join(others)}" if others else ""

    def strays(self):
        return _stray_hooks(self.hooks())

    def _unserve(self):
        if self.server() not in (None, FOREIGN):
            if not shutil.which("codex"):
                raise SetupError("the `codex` CLI isn't on PATH, so remove the server with `codex mcp remove agenda`")
            _must("codex mcp remove", "codex", "mcp", "remove", "agenda")

    def remove(self):
        _all(lambda: _unhook(self.hooks()), self._unserve, self._unplug)
        return []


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

    def _plugins(self):
        """{marketplace: enabled} for each plugin called agenda in `copilot plugin list`; the
        marketplace is "" for one installed straight from a folder or repo (Copilot's older way)."""
        data, found = self._json("plugin", "list"), {}
        if data is not None:
            for p in data:
                if isinstance(p, dict) and p.get("name") == "agenda" and p.get("source") != "builtin":
                    found[str(p.get("marketplace") or "")] = bool(p.get("enabled"))
            return found
        ok, out = _run("copilot", "plugin", "list", timeout=60)  # an older CLI: "  • agenda@hermes-agenda (v1.2.0) (enabled)"
        builtin = False
        for line in out.splitlines() if ok else []:
            if line and not line[0].isspace():
                builtin = line.lower().startswith("built")
            m = re.match(r"^\s+\S\s+agenda(?:@([\w.-]+))?\s+\(v[^)]*\)(.*)$", line)
            if m and not builtin:
                found[m[1] or ""] = "disabled" not in m[2]
        return found

    def plugin(self, plugins=None):
        """enabled, disabled or None: the agenda plugin of the hermes-agenda marketplace."""
        on = (self._plugins() if plugins is None else plugins).get("hermes-agenda")
        return None if on is None else ("enabled" if on else "disabled")

    def direct(self, plugins=None, on=True):
        """Whether agenda is installed (and on, unless on=False) without any marketplace: a copy
        Copilot made itself."""
        plugins = self._plugins() if plugins is None else plugins
        if "" not in plugins or (on and not plugins[""]):
            return False
        copies = _home() / ".copilot" / "installed-plugins" / "_direct"
        if not copies.is_dir():
            return True
        return any((d / "core" / "agenda.py").is_file() for d in copies.iterdir())  # not another plugin of that name

    def _source(self):
        """The hermes-agenda marketplace's source as Copilot prints it ("Local: /path", "GitHub:
        owner/repo"), or None."""
        data = self._json("plugin", "marketplace", "list")
        if data is not None:
            return next((str(m.get("source", "")) for m in data if isinstance(m, dict) and m.get("name") == "hermes-agenda"), None)
        ok, out = _run("copilot", "plugin", "marketplace", "list", timeout=60)  # "  • hermes-agenda (Local: /path)"
        m = re.search(r"^\s*\S\s+hermes-agenda \((.+?)\)\s*$", out, re.M) if ok else None
        return m[1] if m else None

    def market(self, src=None):
        """Where the hermes-agenda marketplace comes from: a local folder, "other", or None."""
        src = self._source() if src is None else src
        if not src:
            return None
        return (_local(src[7:].strip()) or "other") if src.startswith("Local: ") else "other"

    def foreign(self, src=None):
        """Why the hermes-agenda marketplace or the agenda plugin from it isn't this plugin, or "": its
        folder or Copilot's copy holds no agenda core, or it comes from a repo that isn't hermes-agenda."""
        src = self._source() if src is None else src
        copy = _home() / ".copilot" / "installed-plugins" / "hermes-agenda" / "agenda"
        if copy.is_dir() and not (copy / "core" / "agenda.py").is_file():
            return f"the agenda plugin Copilot keeps in {_short(copy)} isn't this one"
        if not src:
            return ""
        place = self.market(src)
        if place not in (None, "other") and os.path.isdir(place) and not Path(place, "core", "agenda.py").is_file():
            return f"the hermes-agenda marketplace in {place} isn't this plugin's"
        repo = src.split(":", 1)[1].strip() if src.startswith(("GitHub:", "Git:", "URL:")) else None
        if repo and not _REPO.search(repo):
            return f"the hermes-agenda marketplace comes from {repo}, which isn't this plugin's repo"
        return ""

    def _here(self, market):
        return market not in (None, "other") and os.path.realpath(market) == str(ROOT)

    def _stale(self, market):  # a local marketplace whose folder is gone: a clone of this plugin that moved
        return market not in (None, "other") and not os.path.exists(market)

    def _forget(self):
        """Drop a marketplace whose folder is gone. Copilot can't read it any more, so it refuses a
        plain remove; --force takes the marketplace and the plugin loaded from it."""
        _must("copilot plugin marketplace remove", "copilot", "plugin", "marketplace", "remove", "hermes-agenda", "--force")

    def install(self):
        plugins = self._plugins()
        market, plugin = self.market(), self.plugin(plugins)
        if self._stale(market):
            self._forget()
            market, plugin = None, None
        if self.direct(plugins) and plugin != "enabled":
            return ["already installed straight from a folder or repo, without a marketplace; left as is"]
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
        plugins, src = self._plugins(), self._source()
        market, plugin, direct = self.market(src), self.plugin(plugins), self.direct(plugins)
        if self.foreign(src) and not direct:
            return "off", self.foreign(src)
        if self._stale(market):
            return "problem", f"points at {market}, which is gone: run setup again"
        if direct and plugin == "enabled" and not self.foreign(src):
            return "problem", "installed twice (straight from a folder, and from a marketplace): two copies of the tool"
        if direct:
            return "wired", "without a marketplace"
        if self._here(market):
            return ("wired", "") if plugin == "enabled" else ("partial", "marketplace added, plugin not on: run setup again")
        return ("wired", "from another source") if market and plugin == "enabled" else ("off", "")

    def has(self):
        if not self.found():
            return False
        plugins, src = self._plugins(), self._source()
        if self.direct(plugins, on=False):
            return True
        return (self.market(src) is not None or self.plugin(plugins) is not None) and not self.foreign(src)

    def theirs(self):
        return f"left as is: {self.foreign()}" if self.found() and self.foreign() else ""

    def remove(self):
        """Every install of agenda: from this clone, another one, or GitHub, and a direct install."""
        plugins, src = self._plugins(), self._source()
        market, direct = self.market(src), self.direct(plugins, on=False)
        if self.foreign(src):
            pass  # someone else's marketplace and plugin by those names
        elif self._stale(market):
            self._forget()
        elif market is not None or self.plugin(plugins):
            if self.plugin(plugins):
                _must("copilot plugin uninstall", "copilot", "plugin", "uninstall", PLUGIN)
            if market is not None:
                _must("copilot plugin marketplace remove", "copilot", "plugin", "marketplace", "remove", "hermes-agenda")
        if direct:
            _must("copilot plugin uninstall", "copilot", "plugin", "uninstall", "agenda")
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
        return _local(s) is None and bool(_REPO.search(s.strip()))

    def _lists(self, data):
        for k in self.KEYS:
            if k in data and not isinstance(data[k], list):
                raise SetupError(f"`{k}` in {_short(self.file())} isn't a list; left as is")
        return [e for k in self.KEYS for e in data.get(k, [])]

    def _drop(self, data, every=False):
        """Take this plugin's folders out of the plugin lists; every: its packages (github:...) too."""
        changed = False
        for k in self.KEYS:
            keep = [e for e in data.get(k, []) if not (self._mine(e) or (every and self._other(e)))]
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

    def strays(self):
        try:
            gone = [_local(self._spec(e)) for e in self._lists(_read(self.file()))]
        except SetupError:
            return []
        return [f"the plugin list in {_short(self.file())} names {p}, which is missing"
                for p in gone if p and not os.path.exists(p) and not _was_ours(p)]

    def has(self):
        try:
            return any(self._mine(e) or self._other(e) for e in self._lists(_read(self.file())))
        except SetupError:  # can't parse it: if we're in it, uninstall should say it couldn't take us out
            return _mentions(self.file(), "hermes-agenda", str(ROOT), *_clones())

    def remove(self):
        f = self.file()
        if f.exists():
            data = _read(f)
            self._lists(data)
            if self._drop(data, every=True):
                _write(f, data)
        return []


class Pi(Agent):
    id, name, shows = "pi", "Pi", "every turn"
    REMOTE = re.compile(r"^(?:npm|git|https?|ssh|git\+\w+):|^[\w.-]+@[\w.-]+:")  # a package source that isn't a folder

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
            src = re.sub(r"\s+\(filtered\)$", "", src)  # a package with only some of its parts switched on
            local = not self.REMOTE.match(src)  # a folder inside Pi's own is kept as a bare `agenda`: no ./ to go by
            if local and not folder:
                folder = os.path.normpath(os.path.join(base, os.path.expanduser(src)))
            found.append((src, folder or "", local))
        return found

    def _sort(self):
        """(this clone's folders as Pi has it, once per way it was installed; folders of clones that
        moved away; other installs)."""
        mine, gone, other = [], [], []
        for src, folder, local in self.packages():
            if local and os.path.realpath(folder) == str(ROOT):
                mine.append(folder)
            elif local and _was_ours(folder):
                gone.append(folder)
            elif (not local and _REPO.search(src)) or (local and folder and Path(folder, "adapters", "pi", "agenda.ts").exists()):
                other.append(src if not local else folder)
        return mine, gone, other

    def install(self):
        mine, gone, other = self._sort()
        twice = len(mine) > 1  # `pi remove` takes every entry for a folder, so all go and one comes back
        for folder in dict.fromkeys(gone + (mine if twice else [])):
            _must("pi remove", "pi", "remove", folder)
        if mine and not twice:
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
        if len(mine) > 1:
            return "problem", f"installed {len(mine)} times: run setup again"
        if gone:
            return "problem", f"points at {gone[0]}, which is gone: run setup again"
        if mine:
            return "wired", ""
        return ("wired", f"as {other[0]}") if other else ("off", "")

    def has(self):
        if not self.found():
            return False
        return any(self._sort())

    def strays(self):
        if not self.found():
            return []
        return [f"Pi lists the package {folder}, which is missing" for _, folder, local in self.packages()
                if local and folder and not os.path.exists(folder) and not _was_ours(folder)]

    def remove(self):
        mine, gone, other = self._sort()  # other: from GitHub or npm, or another clone
        for source in dict.fromkeys(mine + gone + other):  # Pi matches a package by the source it was given
            _must("pi remove", "pi", "remove", source)
        return []


class Antigravity(Agent):
    id, name, shows = "antigravity", "Antigravity", "every turn"

    def found(self):
        return bool(shutil.which("agy"))

    def plan(self):
        return [f"`agy plugin install {_short(ROOT)}` (copies the plugin: `agenda update` refreshes it)"]

    def listed(self):
        """The plugin Antigravity has under the name `agenda`, as (state, ours), or None when there's
        none. It keeps a copy of a plugin and says where; ours has the agenda core in it. `agy
        plugin install` replaces a plugin of the same name without asking, so someone else's
        `agenda` (or one whose copy can't be found and checked) is never installed over or removed."""
        ok, out = _run("agy", "plugin", "list", "--json", timeout=60, stderr=False)
        try:
            data = json.loads(out) if ok else None
        except ValueError:
            data = None
        if isinstance(data, list):
            p = next((x for x in data if isinstance(x, dict) and x.get("name") == "agenda"), None)
            if p is None:
                return None
            state, folder = ("enabled" if p.get("enabled") else "disabled"), p.get("path")
        else:  # an agy without --json prints `- agenda (enabled, 1.2.0)`, and keeps plugins here
            ok, out = _run("agy", "plugin", "list", timeout=60)
            m = re.search(r"^\s*-\s*agenda\s*\(([^)]*)\)", out, re.M) if ok else None
            if not m:
                return None
            state, folder = m[1], str(_home() / ".gemini" / "config" / "plugins" / "agenda")
        return state, isinstance(folder, str) and Path(folder, "core", "agenda.py").is_file()

    def install(self):
        have = self.listed()
        if have and not have[1]:
            raise SetupError("Antigravity already has a plugin called `agenda` that isn't this one; left as is "
                             "(remove it with `agy plugin uninstall agenda`, then run setup again)")
        _must("agy plugin install", "agy", "plugin", "install", str(ROOT))
        return []

    def check(self):
        if not self.found():
            return "off", "`agy` isn't on PATH"
        have = self.listed()
        if have is None:
            return "off", ""
        if not have[1]:
            return "off", "another plugin called `agenda` is in the way"
        return ("partial", "installed but disabled: `agy plugin enable agenda`") if "disabled" in have[0] else ("wired", "")

    def remove(self):
        have = self.listed()
        if have and have[1]:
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


def _managed():
    """This copy is one a plugin manager keeps (and may replace) rather than a clone of the user's."""
    return any(p in str(ROOT) for p in ("/plugins/cache/", "/node_modules/", "/.cache/"))


def _where_warning():
    s = str(ROOT)
    if _managed() or s.startswith(("/tmp/", "/var/folders/")):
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


def _strays(agents):
    for a in agents:
        try:
            notes = a.strays()
        except Exception:
            notes = []
        for n in notes:
            print(f"  {a.id:<12} note: {n}; setup has no record of wiring it, so it's left alone (remove it by hand if it's a leftover)")


def setup(agents=None, yes=False, dry_run=False):
    chosen, bad = _pick(agents)
    if bad:
        print(f"agenda setup: unknown agent(s) {', '.join(bad)}; known: {', '.join(a.id for a in AGENTS)}")
        return 2
    print(f"agenda setup: wiring {_short(BIN)} into the agents on this machine")
    print("  Project sessions include global tasks (formerly personal) by default. "
          "To hide them, run `agenda config show_global off` before starting a session.")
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
    if not _remember():
        print(f"note: couldn't write {_short(_clones_file())}; without it a later setup can't tell this clone's entries "
              "apart from another tool's, so if you move the clone, remove its old entries by hand")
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
        print(_where_warning())  # advisory: running setup here again cannot fix the location
    for a in chosen:
        state, detail = _check(a)
        problems += state in ("partial", "problem")
        print(f"  {a.id:<12} {state:<8} {a.shows if state == 'wired' else ''}" + (f" ({detail})" if detail else ""))
    _strays(chosen)
    return 1 if problems else 0


def update():
    """Pull this clone and refresh Antigravity's copy of it, then check every agent setup wired with the
    new code. Nothing is rewired here: whatever doctor reports, `agenda setup` repairs, and it asks first."""
    print(f"agenda update: {_short(ROOT)}")
    if _managed():
        print("  this copy belongs to a plugin manager: update it where it came from")
        return 1
    ok, top = _run("git", "-C", str(ROOT), "rev-parse", "--show-toplevel")
    if not ok or os.path.realpath(top.strip()) != os.path.realpath(ROOT):
        print("  this copy isn't a git clone, so there's nothing to pull: update it the way it was installed")
        return 1

    def state(a):
        try:
            return a.check()[0] if a.found() else "off"
        except Exception:
            return "off"
    states = {a.id: state(a) for a in AGENTS}
    wired = [i for i, st in states.items() if st != "off"]
    old = _run("git", "-C", str(ROOT), "rev-parse", "HEAD")[1].strip()
    # never stash and re-apply local edits: a fast-forward that would touch them stops instead
    ok, out = _run("git", "-C", str(ROOT), "-c", "merge.autostash=false", "-c", "rebase.autostash=false",
                   "-c", "pull.rebase=false", "pull", "--ff-only", "--quiet", timeout=300)
    if not ok:
        print("  git pull failed, so nothing was changed:")
        print("".join(f"    {l}\n" for l in out.strip().splitlines()[-8:]), end="")
        return 1
    new = _run("git", "-C", str(ROOT), "rev-parse", "HEAD")[1].strip()
    if new == old:
        print("  already up to date")
    else:
        log = _run("git", "-C", str(ROOT), "log", "--format=%h %s", f"{old}..{new}")[1].strip().splitlines()
        print(f"  {len(log)} new commit{'s' if len(log) != 1 else ''}:")
        for line in log[:10]:
            print(f"    {line[:100]}")
        if len(log) > 10:
            print("    ...")
    failed = 0
    if states.get("antigravity") == "wired":  # it runs a copy, which only a reinstall refreshes
        try:
            _must("agy plugin install", "agy", "plugin", "install", str(ROOT))
            print("  antigravity  copy refreshed")
        except SetupError as e:
            failed = 1
            print(f"  antigravity  failed to refresh its copy: {e}")
    if shutil.which("hermes"):
        print("  hermes keeps its own copy: `hermes plugins update agenda`")
    if not wired:
        print("  no agents here have agenda from setup: `agenda setup` wires them")
        return failed
    print()
    sys.stdout.flush()  # the new code does the checking
    r = subprocess.run([sys.executable, str(BIN), "doctor", "--agent", ",".join(wired)])
    if r.returncode:
        print("`agenda setup` repairs what doctor reports (it shows what it will change and asks first)")
    if new != old:
        print("restart running agents to load the new version")
    return failed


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
    for a in chosen:  # what uninstall can't reach from here
        if has(a):
            continue
        state, detail = _check(a)
        if state == "wired":
            print(f"  {a.id:<12} still has agenda {detail or 'another way'}: remove it there")
        elif a.theirs():
            print(f"  {a.id:<12} {a.theirs()}")
    if shutil.which("hermes"):
        print("  hermes       not touched: `hermes plugins remove agenda` takes it out of Hermes")
    _strays(chosen)
    return 1 if failed else 0
