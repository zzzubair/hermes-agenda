"""Exercise the real client and host processes without an sshd or network access."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin" / "agenda"

# Substitute only the transport. Neither the command nor the server interpreter
# receives the client's environment, working directory or filesystem preferences.
SSH = r'''#!/usr/bin/env python3
import os, sys
from pathlib import Path
home = Path(os.environ["TEST_HOST"])
assert sys.argv[-3:] == ["--", "my-box", 'exec "$HOME/.local/bin/agenda" _serve']
assert "-oBatchMode=yes" in sys.argv and "-oStrictHostKeyChecking=yes" in sys.argv
if os.environ.get("TEST_OFFLINE"):
    sys.exit("unreachable")
os.chdir(home)
os.execve(sys.executable, [sys.executable, os.environ["TEST_BIN"], "_serve"],
          {"PATH": os.environ["PATH"], "HOME": str(home)})
'''


class Connection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.host = self.base / "host"
        self.host.mkdir()
        ssh = self.base / "ssh"
        ssh.write_text(SSH)
        ssh.chmod(0o700)
        self.repo = self.base / "widget"
        self.clone = self.base / "a different path"
        self.other = self.base / "other"
        for folder, url in ((self.repo, "git@github.com:me/widget.git"),
                            (self.clone, "https://user:secret@github.com/me/widget.git?token=private"),
                            (self.other, "https://github.com/you/widget.git")):
            (folder / ".git").mkdir(parents=True)
            (folder / ".git/config").write_text(f'[remote "origin"]\nurl = {url}\n')
        self.env = {"PATH": f"{self.base}:{os.environ['PATH']}", "TEST_HOST": str(self.host), "TEST_BIN": str(BIN)}

    def cli(self, *args, machine="one", cwd=None, ok=True, stdin="", **env):
        result = subprocess.run([sys.executable, str(BIN), *args], input=stdin, text=True, capture_output=True,
                                env={**self.env, "HOME": str(self.base / machine), **env}, cwd=cwd or self.repo, timeout=12)
        self.assertEqual(result.returncode == 0, ok, (result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def connect(self, *machines):
        for machine in machines:
            self.assertIn("Connected", self.cli("connect", "my-box", machine=machine))

    def test_two_clients_share_a_repo_and_global_but_keep_local_settings_and_data(self):
        self.cli("add", "left locally", "--global")
        self.connect("one", "two")
        self.assertIn("via SSH", self.cli("status"))
        self.assertNotIn("locally", self.cli("list", "--all"))
        self.cli("add", "to share", "--global", "--when", "+2h")
        self.cli("add", "first widget", "--when", "+1h")
        self.cli("add", "other widget", "--when", "+1h", cwd=self.other)
        self.cli("config", "show_global", "off", machine="two")
        for machine, folder in (("one", self.repo), ("two", self.clone)):
            for args in (("list",), ("hook", "text", "same-session")):
                out = self.cli(*args, cwd=folder, machine=machine)
                self.assertIn("first widget", out)
                self.assertNotIn("other widget", out)
                self.assertEqual("to share" in out, machine == "one")
            self.assertEqual(self.cli("hook", "text", "same-session", cwd=folder, machine=machine), "")
        self.assertIn("to share", self.cli("list", "--global", machine="two"))
        self.cli("disconnect", TEST_OFFLINE="yes")
        self.assertIn("left locally", self.cli("list"))
        self.assertNotIn("first widget", self.cli("list", "--all"))
        self.assertIn("first widget", self.cli("list", machine="two"))
        self.assertNotIn("left locally", self.cli("list", "--all", machine="host"))

    def test_concurrent_writes_archive_and_id_based_changes_use_host_lock(self):
        self.connect("one", "two")
        def add(n):
            return self.cli("add", f"item {n}", machine=["one", "host", "two"][n % 3])[7:11]
        with ThreadPoolExecutor(6) as pool:
            ids = list(pool.map(add, range(15)))
        self.assertEqual(len(set(ids)), 15)
        self.assertEqual(self.cli("list").count("item "), 15)
        self.cli("edit", ids[1], "--global", machine="two")
        self.cli("done", ids[1], "--note", "completed")
        self.assertIn("completed", self.cli("search", "item 1", "--global", machine="host"))
        self.assertEqual(self.cli("list", machine="two").count("item "), 14)

    def test_mcp_call_resolves_paths_locally_and_never_copies_credentials(self):
        self.connect("one")
        text = "O'Reilly $HOME \u2603"
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "agenda", "arguments": {"action": "add", "project": str(self.clone), "text": text}}}
        result = json.loads(self.cli("mcp", stdin=json.dumps(msg) + "\n"))["result"]
        self.assertFalse(result["isError"], result)
        self.assertIn(text, self.cli("list", "--project", str(self.repo)))
        items = (self.host / ".hermes/agenda/open.json").read_text()
        self.assertEqual(json.loads(items)[0]["project"], "github.com/me/widget")
        for forbidden in ("secret", "private", str(self.clone)):
            self.assertNotIn(forbidden, items)

    def test_local_paths_never_collide_and_follow_a_new_remote(self):
        self.connect("one", "two")
        folder = self.base / "scratch"
        folder.mkdir()
        self.cli("add", "one only", cwd=folder)
        self.assertNotIn("one only", self.cli("list", cwd=folder, machine="two"))
        self.assertNotIn("one only", self.cli("list", cwd=folder, machine="host"))
        self.cli("disconnect")
        self.connect("one")
        self.assertIn("one only", self.cli("list", cwd=folder))
        (folder / ".git").mkdir()
        (folder / ".git/config").write_text('[remote "origin"]\nurl = git@github.com:me/widget.git\n')
        self.cli("add", "new", cwd=folder)
        self.assertIn("one only", self.cli("list", machine="two", cwd=self.clone))

    def test_a_host_folder_has_a_selector_even_when_the_client_has_the_same_path(self):
        self.connect("one")
        folder = self.base / "host projects"
        folder.mkdir()
        self.cli("add", "on the host", machine="host", cwd=folder)
        self.cli("add", "on the client", cwd=folder)
        key = f"key:{folder}"
        self.assertIn(key, self.cli("projects"))
        listed = self.cli("list", "--project", key)
        self.assertIn("on the host", listed)
        self.assertNotIn("on the client", listed)
        self.assertIn("on the client", self.cli("list", "--project", str(folder)))

    def test_explicit_repo_url_resolves_without_storing_credentials(self):
        self.connect("one")
        self.cli("add", "task", "--project", "https://someone:password@github.com/me/widget.git?key=secret")
        self.assertIn("task", self.cli("list", "--project", ".", cwd=self.clone))
        data = (self.host / ".hermes/agenda/open.json").read_text()
        self.assertNotIn("password", data)
        self.assertNotIn("secret", data)

    def test_failure_never_forks_the_store_or_leaks_local_items(self):
        self.cli("add", "private", "--global", "--when", "+1h")
        self.assertIn("unreachable", self.cli("connect", "my-box", TEST_OFFLINE="1", ok=False))
        self.assertIn("private", self.cli("list"))
        self.connect("one")
        self.assertIn("unreachable", self.cli("add", "lost", ok=False, TEST_OFFLINE="1"))
        self.assertIn("unreachable", self.cli("list", ok=False, TEST_OFFLINE="1"))
        self.assertEqual(self.cli("hook", "text", TEST_OFFLINE="1"), "")
        self.assertNotIn("lost", self.cli("list"))
        self.cli("disconnect")
        self.assertNotIn("lost", self.cli("list"))
        self.assertIn("private", self.cli("list"))

    def test_wrong_store_and_chains_are_rejected(self):
        self.connect("one")
        path = self.host / ".hermes/agenda/client.json"
        path.write_text(json.dumps({"id": "b" * 32}))
        self.assertIn("store changed", self.cli("add", "misdirected", ok=False))
        self.assertFalse((path.parent / "open.json").exists())
        path.write_text(json.dumps({"host": "another", "store": "a" * 32, "id": "b" * 32}))
        self.assertIn("is a client", self.cli("connect", "my-box", machine="two", ok=False))

    def test_bad_preferences_fail_closed_and_host_cannot_be_an_option(self):
        for host in ("-bad", "me@-box", "my-box command", "mine;who", "me@domain@host"):
            self.assertIn("host alias", self.cli("connect", host, ok=False))
        self.connect("one")
        path = self.base / "one/.hermes/agenda/client.json"
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        path.write_text("{")
        self.assertIn("invalid preferences", self.cli("add", "fail", ok=False))
        self.assertFalse((path.parent / "open.json").exists())
        self.assertEqual(self.cli("hook", "text"), "")

    def test_hermes_adapter_and_cli_share_the_connected_profile(self):
        self.connect("one")
        spec = importlib.util.spec_from_file_location("agenda_hermes_test", ROOT / "__init__.py")
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        with patch.dict(os.environ, self.env), patch.object(adapter, "_home", return_value=self.base / "one/.hermes"):
            ctx = Mock()
            ctx.get_config.return_value = None
            adapter.register(ctx)
            call = ctx.register_tool.call_args.kwargs["handler"]
            self.assertIn("added", call({"action": "add", "text": "from Hermes", "when": "+1h"}))
            self.assertIn("from Hermes", self.cli("list", "--global", machine="host"))
            self.cli("add", "from client", "--when", "+1h")
            text = adapter.on_pre_llm_call(session_id="chat")["context"]
            self.assertIn("from Hermes", text)
            self.assertIn("widget 1", text)
            self.assertNotIn("from client", text)
