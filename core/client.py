"""Per-profile preferences and optional SSH access to one Agenda store.

Resolve projects on the machine with the checkout. Run each operation, including
locking and alarm cancellation, on the machine with the store. No shell arguments
come from tasks or project metadata. No retries or local fallback on SSH failure.
"""
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile

PROTOCOL = 1
REMOTE_COMMAND = 'exec "$HOME/.local/bin/agenda" _serve'
HOST = re.compile(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
ID = re.compile(r"[0-9a-f]{32}")


def _valid_id(value):
    return isinstance(value, str) and ID.fullmatch(value)


def _check_host(host):
    if not isinstance(host, str) or not HOST.fullmatch(host):
        raise ValueError("use an SSH host alias or user@host without extra options")


def _request(host, message, timeout=58):
    _check_host(host)
    argv = ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=3",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oForwardX11=no", "--", host, REMOTE_COMMAND]
    try:
        r = subprocess.run(argv, input=json.dumps({"protocol": PROTOCOL, **message}).encode(),
                           capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"SSH to {host} timed out")
    except OSError as e:
        raise ValueError(f"can't run ssh: {e}")
    if r.returncode:
        reason = r.stderr.decode(errors="replace").strip().splitlines()
        raise ValueError(f"SSH to {host} failed: {reason[-1][:240] if reason else r.returncode}")
    try:
        reply = json.loads(r.stdout)
    except ValueError:
        reply = None
    if not isinstance(reply, dict) or reply.get("protocol") != PROTOCOL or "result" not in reply:
        raise ValueError(f"unexpected reply from {host}. Check ~/.local/bin/agenda and update Agenda on both machines")
    if reply.get("error"):
        raise ValueError(f"{host}: {reply['error']}")
    return reply["result"]


def _client_scope(scope, client_id):
    """A Git remote travels unchanged. Two clients' /work/demo folders are unrelated,
    even when one later gets a Git remote. Never send the client's absolute paths."""
    def key(k):
        if not k or not os.path.isabs(k):
            return k
        digest = hashlib.sha256(f"{client_id}:{k}".encode()).hexdigest()[:16]
        return f"folder/{digest}"
    return scope._replace(key=key(scope.key), alt=key(scope.alt))


class Client:
    def __init__(self, core):
        self.core = core

    def _file(self):
        return self.core._dir() / "client.json"

    def _read(self):
        path = self._file()
        try:
            data = json.loads(path.read_bytes())
        except FileNotFoundError:
            return {}
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("show_global", True), bool):
            raise ValueError(f"invalid preferences in {path}")
        if "id" in data and not _valid_id(data["id"]):
            raise ValueError(f"invalid identity in {path}")
        if "host" in data or "store" in data:
            _check_host(data.get("host"))
            if "id" not in data or not _valid_id(data.get("store")):
                raise ValueError(f"invalid connection in {path}")
        return data

    def _save(self, data):
        # Caller holds the same lock as task writes. Readers see either complete version.
        path = self._file()
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(json.dumps(data, indent=2).encode())
        os.replace(tmp.name, path)

    def _show(self, data):
        value = str(self.core.setting("show_global", data.get("show_global", True))).lower().strip()
        if value not in ("1", "0", "on", "off", "yes", "no", "true", "false"):
            raise ValueError("AGENDA_SHOW_GLOBAL must be on or off")
        return value in ("1", "on", "yes", "true")

    def config(self, value=None):
        if value is not None:
            if value not in ("on", "off"):
                raise ValueError("use agenda config show_global on|off")
            with self.core._lock(timeout=3):
                data = self._read()
                self._save({**data, "show_global": value == "on"})
        show = self._show(self._read())
        override = " (overridden by AGENDA_SHOW_GLOBAL)" if self.core.setting("show_global", None) is not None else ""
        return f"show_global {'on' if show else 'off'}{override}"

    def connect(self, host):
        _check_host(host)
        data = self._read()
        if data.get("host"):
            if data["host"] == host:
                return self.status()
            raise ValueError("already connected. Run agenda disconnect before switching hosts")
        remote = _request(host, {"op": "connect"}, timeout=8)
        if not isinstance(remote, dict) or not _valid_id(remote.get("id")) or not isinstance(remote.get("path"), str):
            raise ValueError(f"invalid store identity from {host}")
        with self.core._lock(timeout=3):
            data = self._read()
            if "host" in data:
                raise ValueError("connection changed. Check agenda status")
            data.setdefault("id", secrets.token_hex(16))
            if data["id"] == remote["id"]:
                raise ValueError("this is already the local store")
            self._save({**data, "host": host, "store": remote["id"]})
        return (f"Connected to {host}:{remote['path']}. Local items stay in {self.core._dir()} and aren't uploaded. "
                "Use agenda disconnect to return to them.")

    def disconnect(self):
        with self.core._lock(timeout=3):
            data = self._read()
            if "host" in data:
                del data["host"], data["store"]
                self._save(data)
        return f"Using {self.core._dir()} locally. Remote items are unchanged."

    def status(self, scope=None):
        data = self._read()
        location = str(self.core._dir())
        if "host" in data:
            host = data["host"]
            path = _request(host, {"op": "status", "store": data["store"]}, timeout=8)
            location = f"{host}:{path} via SSH"
            if scope:
                scope = _client_scope(scope, data["id"])
        else:
            self.core._load()
        project = f"\nProject: {scope.key or scope.kind}" if scope else ""
        return f"Store: {location}{project}\n{self.config()}"

    def _remote(self, data, op, scope, **fields):
        settings = {k: self.core.setting(k, None) for k in ("timezone", "max_tokens", "user_name")}
        return _request(data["host"], {
            "op": op, "store": data["store"], "scope": _client_scope(scope, data["id"]),
            "show_global": self._show(data), "settings": settings, **fields,
        }, timeout=5 if op == "due" else 58)

    def handle(self, args, scope=None, **_):
        scope = scope or self.core.GLOBAL
        sent_write = False
        try:
            data = self._read()
            if "host" not in data:
                return self.core.handle(args, scope, show_global=self._show(data))
            args = self.core._clean(args)
            project = args.get("project")
            target = None
            if args["action"] not in ("add", "edit", "list", "search"):
                args.pop("project", None)
            elif project and self.core.is_path(project):
                target = _client_scope(self.core._resolve(project, []), data["id"])
                args["project"] = target.key or target.kind
            sent_write = args["action"] not in self.core.READS
            text = self._remote(data, "call", scope, args=args, target=target)
            if not isinstance(text, str):
                raise ValueError("invalid reply from the Agenda host")
            return text
        except (ValueError, OSError) as e:
            note = ". Check agenda list --all before retrying. The change may have reached the host" if sent_write else ""
            return f"error: {e}{note}"

    def due_now(self, session_id=None, first_turn=False, scope=None):
        scope = scope or self.core.GLOBAL
        try:
            data = self._read()
            if "host" not in data:
                return self.core.due_now(session_id, first_turn, scope, self._show(data))
            sid = f"{data['id']}:{session_id}" if session_id else None
            text, fresh = self._remote(data, "due", scope, session_id=sid, first_turn=first_turn)
            return text, fresh
        except (ValueError, OSError, TypeError):
            return None, False  # an offline hook mustn't interrupt a chat or expose stale local tasks

    def _serve(self, msg):
        """Handle exactly one request in a fresh process on the store host."""
        if msg["protocol"] != PROTOCOL:
            raise ValueError("update Agenda on both machines")
        op = msg["op"]
        data = self._read()
        if "host" in data:
            raise ValueError("this machine is a client. Connect directly to the machine holding the lists")
        if op == "connect":
            with self.core._lock(timeout=3):
                data = self._read()
                if "host" in data:
                    raise ValueError("this machine is a client")
                self.core._load()
                if "id" not in data:
                    data["id"] = secrets.token_hex(16)
                    self._save(data)
                return {"id": data["id"], "path": str(self.core._dir())}
        if not data.get("id") or data["id"] != msg["store"]:
            raise ValueError("the store changed. Verify the host and profile before reconnecting")
        if op == "status":
            self.core._load()
            return str(self.core._dir())
        settings = msg["settings"]
        self.core.configure(setting=lambda k: settings.get(k) or os.environ.get("AGENDA_" + k.upper()))
        scope = self.core.Scope(*msg["scope"])
        if op == "due":
            return self.core.due_now(msg["session_id"], msg["first_turn"], scope, msg["show_global"])
        if op == "call":
            target = self.core.Scope(*msg["target"]) if msg["target"] else None
            return self.core.handle(msg["args"], scope, project_scope=target, show_global=msg["show_global"])
        raise ValueError("unknown operation")

    def serve(self):
        reply = {"protocol": PROTOCOL, "result": None}
        try:
            reply["result"] = self._serve(json.load(sys.stdin))
        except (OSError, KeyError, ValueError, TypeError, AttributeError, self.core.StoreBusy, self.core.StoreError) as e:
            reply["error"] = str(e)
        print(json.dumps(reply))
