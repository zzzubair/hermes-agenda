"""Regression tests for the shared core and bin/agenda. Stdlib only: python3 -m unittest discover tests"""
import importlib.util, json, os, re, shutil, stat, subprocess, sys, tempfile, unittest
from unittest import mock
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "agenda"


def load_core():
    spec = importlib.util.spec_from_file_location("agenda_core_test", ROOT / "core" / "agenda.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "agenda"
        self.env = {**os.environ, "AGENDA_DIR": str(self.dir), "HERMES_HOME": str(Path(self.tmp.name) / "hermes")}
        self.env.pop("AGENDA_PROJECT", None)
        self.env.pop("AGENDA_SHOW_GLOBAL", None)
        self.core = load_core()
        self.core.configure(data_dir=lambda: self.dir, setting=lambda k: None)

    def tearDown(self):
        os.chmod(self.dir, 0o755) if self.dir.exists() else None
        self.tmp.cleanup()

    def run_bin(self, *args, stdin="", env=None):
        return subprocess.run([sys.executable, str(BIN), *args], input=stdin, capture_output=True,
                              text=True, env=env or self.env, timeout=30, cwd=ROOT)  # the plugin folder: personal

    def add(self, text="t", when="+1h", **kw):
        out = self.core.handle({"action": "add", "text": text, "when": when, "context": "c", **kw})
        self.assertTrue(out.startswith("added ["), out)
        return out[7:11]

    def items(self):
        return json.loads((self.dir / "open.json").read_text())


class StoreSafety(Store):
    def test_corrupt_store_is_an_error_and_untouched(self):
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_text('[{"id": "ab')
        self.assertTrue(self.core.handle({"action": "list"}).startswith("error:"))
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertEqual((self.dir / "open.json").read_text(), '[{"id": "ab')
        self.assertEqual(self.core.due_now("s"), (None, False))

    def test_list_does_not_create_the_store(self):
        self.assertEqual(self.core.handle({"action": "list"}), "agenda empty")
        self.assertFalse(self.dir.exists())

    def test_read_only_store_still_lists(self):
        self.add("readable")
        os.chmod(self.dir / ".lock", stat.S_IRUSR)
        os.chmod(self.dir, stat.S_IRUSR | stat.S_IXUSR)
        self.assertIn("readable", self.core.handle({"action": "list"}))
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c"}).startswith("error:"))

    def test_close_is_idempotent_after_a_failed_save(self):
        iid = self.add()
        real = self.core._save
        self.core._save = lambda items: (_ for _ in ()).throw(OSError(28, "No space left on device"))
        self.assertTrue(self.core.handle({"action": "done", "id": iid}).startswith("error:"))
        self.core._save = real
        self.assertEqual(self.core.handle({"action": "done", "id": iid}), f"done [{iid}] archived")
        lines = (self.dir / "archive.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(self.items(), [])

    def test_ids_are_unique(self):
        ids = iter(["aaaa", "aaaa", "bbbb"])
        with mock.patch.object(self.core.secrets, "token_hex", side_effect=lambda n: next(ids) if n == 2 else os.urandom(n).hex()):
            self.assertEqual(self.add(), "aaaa")
            self.assertEqual(self.add(), "bbbb")

    def test_arguments_are_validated(self):
        h = self.core.handle
        self.assertTrue(h({"action": "add", "text": 5, "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertTrue(h({"action": "add", "text": "   ", "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertTrue(h({"action": "nope"}).startswith("error:"))
        self.assertTrue(h(None).startswith("error:"))
        self.assertTrue(h({"action": "add", "text": "x", "when": "+1h", "context": "c", "owner": "bob"}).startswith("error:"))


    def test_reused_short_id_still_archives_both(self):
        ids = iter(["aaaa", "aaaa"])
        with mock.patch.object(self.core.secrets, "token_hex", side_effect=lambda n: next(ids) if n == 2 else os.urandom(n).hex()):
            for text in ("first", "second"):
                self.add(text)
                self.assertEqual(self.core.handle({"action": "done", "id": "aaaa"}), "done [aaaa] archived")
        self.assertEqual(len((self.dir / "archive.jsonl").read_text().splitlines()), 2)

    def test_partial_archive_tail_does_not_swallow_the_next_close(self):
        iid = self.add("kept")
        (self.dir / "archive.jsonl").write_text('{"id": "dead", "text": "cut')
        self.core.handle({"action": "done", "id": iid})
        self.assertIn("kept", self.core.handle({"action": "search", "query": "kept"}))

    def test_failed_close_is_rolled_back_so_later_edits_count(self):
        iid = self.add("old text")
        with mock.patch.object(self.core, "_save", side_effect=OSError(28, "No space left on device")):
            self.assertTrue(self.core.handle({"action": "done", "id": iid}).startswith("error:"))
        self.assertFalse((self.dir / "archive.jsonl").exists())
        self.core.handle({"action": "edit", "id": iid, "text": "new text"})
        self.core.handle({"action": "drop", "id": iid, "note": "moot"})
        recs = [json.loads(l) for l in (self.dir / "archive.jsonl").read_text().splitlines()]
        self.assertEqual([(r["text"], r["status"]) for r in recs], [("new text", "dropped")])

    def legacy(self, iid, text, created):
        return {"id": iid, "text": text, "owner": "me", "created": created, "when": created, "context": "c",
                "history": [[created, "added", ""]]}

    def test_legacy_item_with_a_reused_id_is_still_archived(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        old = {**self.legacy("aaaa", "first", t), "status": "done", "closed": t, "note": ""}
        old["history"].append([t, "done", ""])
        (self.dir / "archive.jsonl").write_text(json.dumps(old) + "\n")
        (self.dir / "open.json").write_text(json.dumps([self.legacy("aaaa", "second", t)]))
        self.assertEqual(self.core.handle({"action": "done", "id": "aaaa"}), "done [aaaa] archived")
        self.assertEqual([r["text"] for r in self.core._records()], ["first", "second"])
        self.assertEqual(self.items(), [])

    def test_interrupted_legacy_close_is_not_closed_twice(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        item = self.legacy("abcd", "shipped", t)
        rec = {**item, "status": "done", "closed": t, "note": "shipped", "history": item["history"] + [[t, "done", "shipped"]]}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")  # 1.0 appended, then died
        (self.dir / "open.json").write_text(json.dumps([item]))
        self.assertTrue(self.core.handle({"action": "drop", "id": "abcd", "note": "cancelled"}).startswith("no open item"))
        self.assertEqual([r["note"] for r in self.core._records()], ["shipped"])

    def test_reused_id_with_a_different_client_is_not_taken_for_a_closed_copy(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        a = {**self.legacy("abcd", "Submit invoice", t), "context": "client A"}
        rec = {**a, "status": "done", "closed": t, "note": "", "history": a["history"] + [[t, "done", ""]]}
        b = {**self.legacy("abcd", "Submit invoice", t), "context": "client B", "owner": "user"}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")
        (self.dir / "open.json").write_text(json.dumps([b]))
        self.assertTrue(self.core.handle({"action": "edit", "id": "abcd", "text": "Submit invoice B"}).startswith("edited"))
        self.assertEqual(self.items()[0]["context"], "client B")

    def test_same_details_but_a_different_alarm_is_a_different_item(self):
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        a = {**self.legacy("abcd", "Submit invoice", t), "wake_id": "cron:aaaaaaaaaaaa"}
        rec = {**a, "status": "done", "closed": t, "note": "", "history": a["history"] + [[t, "done", ""]]}
        b = {**self.legacy("abcd", "Submit invoice", t), "wake_id": "cron:bbbbbbbbbbbb"}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")
        (self.dir / "open.json").write_text(json.dumps([b]))
        self.assertTrue(self.core.handle({"action": "edit", "id": "abcd", "text": "x"}).startswith("edited"))

    def test_adopted_items_alarm_is_queued_for_cancel(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"cron:aaaaaaaaaaaa"}))
        t = datetime.now(timezone.utc).isoformat(timespec="minutes")
        self.dir.mkdir(parents=True)
        a = {**self.legacy("abcd", "x", t), "wake_id": "cron:aaaaaaaaaaaa"}
        rec = {**a, "status": "done", "closed": t, "note": "", "history": a["history"] + [[t, "done", ""]]}
        (self.dir / "archive.jsonl").write_text(json.dumps(rec) + "\n")
        (self.dir / "open.json").write_text(json.dumps([a]))
        self.add("other")
        self.assertEqual([e["id"] for e in json.loads((self.dir / "cancels.json").read_text())], ["cron:aaaaaaaaaaaa"])

    def test_close_waiting_for_the_archive_is_searchable(self):
        iid = self.add("pending close")
        items = self.items()
        items[0].update(status="done", closed=items[0]["created"], note="outcome here")
        (self.dir / "open.json").write_text(json.dumps(items))
        self.assertIn("outcome here", self.core.handle({"action": "search", "query": "pending"}))
        self.assertIn("waiting to move to the archive", self.core.handle({"action": "list"}))

    def test_close_committed_before_a_crash_is_final_and_finishes_later(self):
        iid = self.add("shipped item")
        items = self.items()
        items[0].update(status="done", closed=items[0]["created"], note="shipped")
        (self.dir / "open.json").write_text(json.dumps(items))  # crashed right after the commit
        self.assertTrue(self.core.handle({"action": "drop", "id": iid, "note": "cancelled"}).startswith("no open item"))
        self.assertEqual(self.core.handle({"action": "list"}), "agenda empty")
        self.add("other")
        recs = list(self.core._records())
        self.assertEqual([(r["text"], r["status"], r["note"]) for r in recs], [("shipped item", "done", "shipped")])

    def test_crash_between_archive_and_save_does_not_duplicate(self):
        iid = self.add("once")
        items = self.items()
        items[0].update(status="done", closed=items[0]["created"], note="")
        (self.dir / "open.json").write_text(json.dumps(items))
        (self.dir / "archive.jsonl").write_text(json.dumps(items[0]) + "\n")  # appended, then crashed
        self.add("other")
        self.assertEqual(len(list(self.core._records())), 1)

    def test_torn_utf8_tail_and_line_separator(self):
        iid = self.add("caf\u00e9 \u2028 note")
        (self.dir / "archive.jsonl").write_bytes('{"id": "dead", "text": "caf\u00e9'.encode()[:-1])
        self.core.handle({"action": "done", "id": iid})
        self.assertIn("note", self.core.handle({"action": "search", "query": "note"}))

    def test_bad_bytes_and_bad_fields_are_store_errors(self):
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_bytes(b"[\xff]")
        self.assertTrue(self.core.handle({"action": "list"}).startswith("error:"))
        self.assertEqual(self.run_bin("hook", "text", "s").returncode, 0)
        t = datetime.now(timezone.utc).isoformat()
        (self.dir / "open.json").write_text(json.dumps([{**self.legacy("abcd", "x", t), "history": None}]))
        self.assertTrue(self.core.handle({"action": "edit", "id": "abcd", "text": "y"}).startswith("error:"))

    def test_bad_seen_entries_are_ignored(self):
        self.add()
        h = self.core.hashlib.sha1(self.core.due_now()[0].encode()).hexdigest()[:10]
        (self.dir / "seen.json").write_text('{"s": 5, "t": {"h": 1}, "u": {"h": "%s", "t": 1%s}}' % (h, "0" * 400))
        r = self.run_bin("hook", "text", "u")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[agenda]", r.stdout)

    def test_malformed_record_is_an_error_and_hooks_survive(self):
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_text('[{"id": "bad", "when": 123}]')
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c"}).startswith("error:"))
        self.assertEqual((self.dir / "open.json").read_text(), '[{"id": "bad", "when": 123}]')
        self.assertEqual(self.run_bin("hook", "text", "s").returncode, 0)

    def test_huge_duration_is_a_validation_error(self):
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+99999999999d", "context": "c"}).startswith("error:"))

    def test_busy_store_gives_up_with_an_error(self):
        self.add()
        with open(self.dir / ".lock", "a") as f, mock.patch.object(self.core, "LOCK_WAIT", 0.2):
            self.core.fcntl.flock(f, self.core.fcntl.LOCK_EX)
            self.assertIn("busy", self.core.handle({"action": "list"}))


class FakeAlarms:
    def __init__(self, cancel_error=None, fail_ids=()):
        self.cancel_error, self.fail_ids, self.cancelled, self.n = cancel_error, set(fail_ids), [], 0
        self.off = False

    def set(self, when, prompt):
        if self.off:
            return None, ""
        self.n += 1
        return f"w{self.n}", ""

    def cancel(self, wid, deadline=None):
        self.cancelled.append(wid)
        return "exit 1" if wid in self.fail_ids else self.cancel_error


class Alarms(Store):
    def test_failed_cancel_keeps_the_alarm_id(self):
        self.core.configure(alarms=FakeAlarms(cancel_error="exit 1"))
        iid = self.add(remind_at="+30m")
        out = self.core.handle({"action": "done", "id": iid})
        self.assertIn("alarm w1 may still fire", out)
        rec = json.loads((self.dir / "archive.jsonl").read_text())
        self.assertEqual(rec["stale_alarms"], ["w1"])

    def test_cancel_drops_the_id(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.assertEqual(self.core.handle({"action": "done", "id": iid}), f"done [{iid}] archived")
        self.assertNotIn("wake_id", json.loads((self.dir / "archive.jsonl").read_text()))
        self.assertEqual(alarms.cancelled, ["w1"])

    def test_edit_without_alarms_keeps_the_old_alarm(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.core.configure(alarms=self.core.NoAlarms())
        out = self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"})
        self.assertIn("earlier alarm still stands", out)
        self.assertEqual(self.items()[0]["wake_id"], "w1")

    def test_edit_replaces_then_cancels(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"})
        self.assertEqual(self.items()[0]["wake_id"], "w2")
        self.assertEqual(alarms.cancelled, ["w1"])

    def test_replaced_alarm_that_wont_cancel_is_kept_and_retried(self):
        alarms = FakeAlarms(fail_ids={"w1"})
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.assertIn("alarm w1 may still fire", self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"}))
        self.assertEqual(self.items()[0]["stale_alarms"], ["w1"])
        out = self.core.handle({"action": "done", "id": iid})
        self.assertIn("alarm w1 may still fire", out)
        rec = json.loads((self.dir / "archive.jsonl").read_text())
        self.assertEqual(rec["stale_alarms"], ["w1"])
        self.assertNotIn("wake_id", rec)
        self.assertEqual(alarms.cancelled, ["w1", "w1", "w2"])

    def failing_save_after(self, n):
        real, calls = self.core._save, []
        def save(items):
            calls.append(1)
            if len(calls) > n:
                raise OSError(28, "No space left on device")
            real(items)
        return mock.patch.object(self.core, "_save", side_effect=save)

    def test_no_alarm_is_set_when_the_item_cannot_be_saved(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        with self.failing_save_after(0):
            out = self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "remind_at": "+30m"})
        self.assertTrue(out.startswith("error:"))
        self.assertEqual(alarms.n, 0)

    def test_alarm_is_taken_back_when_its_id_cannot_be_saved(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        with self.failing_save_after(1):
            out = self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "remind_at": "+30m"})
        self.assertTrue(out.startswith("error:"))
        self.assertEqual(alarms.cancelled, ["w1"])
        self.assertEqual(self.items()[0]["text"], "x")  # the item itself was saved first

    def test_alarm_prompt_says_to_check_the_agenda_first(self):
        prompts = []
        class Recorder(FakeAlarms):
            def set(self, when, prompt):
                prompts.append(prompt)
                return super().set(when, prompt)
        self.core.configure(alarms=Recorder())
        iid = self.add(remind_at="+30m")
        tok = self.items()[0]["remind_token"]
        self.assertIn(f"act only if [{iid}] is still open and its line shows '#{tok}'", prompts[0])
        self.assertIn(f"#{tok}", self.core.handle({"action": "list"}))
        self.core.configure(setting=lambda k: "America/New_York" if k == "timezone" else None)
        self.assertIn(f"#{tok}", self.core.handle({"action": "list"}))  # a zone change doesn't break the match

    def test_a_superseded_or_retired_reminder_no_longer_matches(self):
        self.core.configure(alarms=FakeAlarms())
        iid = self.add(remind_at="+30m")
        first = self.items()[0]["remind_token"]
        self.core.handle({"action": "edit", "id": iid, "remind_at": "+30m"})  # same time, new schedule
        self.assertNotIn(f"#{first}", self.core.handle({"action": "list"}))
        self.core.handle({"action": "snooze", "id": iid})
        self.assertNotIn("| reminder", self.core.handle({"action": "list"}))

    def test_interrupted_reminder_is_reported_and_still_shown(self):
        self.core.configure(alarms=FakeAlarms())
        iid = self.add()
        items = self.items()
        items[0].update(remind_at=items[0]["when"], alarm_pending=True)  # died after planning it
        (self.dir / "open.json").write_text(json.dumps(items))
        self.assertIn("reminder", self.core.handle({"action": "list"}))
        self.assertIn("was interrupted", self.core.handle({"action": "add", "text": "y", "when": "+1h", "context": "c"}))
        self.assertNotIn("alarm_pending", self.items()[0])
        self.assertEqual(self.items()[0]["remind_at"], items[0]["when"])

    def test_close_and_snooze_cancel_nothing_until_saved(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        with mock.patch.object(self.core, "_save", side_effect=OSError(28, "No space left on device")):
            self.assertTrue(self.core.handle({"action": "done", "id": iid}).startswith("error:"))
            self.assertTrue(self.core.handle({"action": "snooze", "id": iid}).startswith("error:"))
        self.assertEqual(alarms.cancelled, [])
        self.assertEqual(self.items()[0]["wake_id"], "w1")

    def test_failed_take_back_names_the_alarm(self):
        self.core.configure(alarms=FakeAlarms(cancel_error="exit 1"))
        with self.failing_save_after(1):
            out = self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "remind_at": "+30m"})
        self.assertIn("w1", out)
        self.assertIn("by hand", out)

    def test_cleanup_failure_after_commit_is_a_note_not_an_error(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        with self.failing_save_after(2):  # the edit and the new alarm id are saved; tidying up isn't
            out = self.core.handle({"action": "edit", "id": iid, "text": "new", "remind_at": "+1h"})
        self.assertTrue(out.startswith("edited"), out)
        self.assertIn("next change", out)
        self.assertEqual(self.items()[0]["text"], "new")

    def test_closed_items_alarm_is_retried_until_it_cancels(self):
        alarms = FakeAlarms(fail_ids={"w1"})
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        self.assertIn("may still fire", self.core.handle({"action": "done", "id": iid}))
        self.assertEqual([e["id"] for e in json.loads((self.dir / "cancels.json").read_text())], ["w1"])
        self.add("other")  # still failing: stays queued
        self.assertTrue((self.dir / "cancels.json").exists())
        alarms.fail_ids.clear()
        self.add("another")
        self.assertFalse((self.dir / "cancels.json").exists())
        self.assertEqual(alarms.cancelled.count("w1"), 3)

    def test_queued_cancel_gives_up_after_the_limit(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"w1"}))
        iid = self.add(remind_at="+30m")
        self.core.handle({"action": "done", "id": iid})
        out = ""
        for n in range(self.core.RETRY_MAX):
            out = self.core.handle({"action": "add", "text": f"x{n}", "when": "+1h", "context": "c"})
            if "gave up" in out:
                break
        self.assertIn("gave up cancelling alarm w1", out)
        self.assertFalse((self.dir / "cancels.json").exists())

    def test_skipped_retries_are_not_counted(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"w1"}))
        iid = self.add(remind_at="+30m")
        with mock.patch.object(self.core, "CALL_BUDGET", -1):
            self.core.handle({"action": "done", "id": iid})
            for n in range(self.core.RETRY_MAX + 2):
                self.core.handle({"action": "add", "text": f"x{n}", "when": "+1h", "context": "c"})
        self.assertEqual(json.loads((self.dir / "cancels.json").read_text())[0]["tries"], 0)

    def test_misshapen_queue_is_kept_not_overwritten(self):
        self.core.configure(alarms=FakeAlarms(fail_ids={"w2"}))
        self.dir.mkdir(parents=True)
        (self.dir / "cancels.json").write_text('{"id": "w1", "item": "x", "tries": 1}')
        iid = self.add(remind_at="+30m")
        self.core.handle({"action": "done", "id": iid})
        self.assertEqual((self.dir / "cancels.json").read_text(), '{"id": "w1", "item": "x", "tries": 1}')
        self.assertEqual(self.items()[0]["status"], "done")  # committed; finishes once the file is fixed

    def test_interrupted_replacement_retires_the_old_alarm(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        items = self.items()
        items[0].update(remind_token="new123", alarm_pending=True)  # died while replacing w1
        (self.dir / "open.json").write_text(json.dumps(items))
        self.add("other")
        self.assertIn("w1", alarms.cancelled)
        self.assertEqual(self.items()[0]["remind_token"], "new123")

    def test_out_of_time_alarms_wait_for_the_next_call(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        with mock.patch.object(self.core, "CALL_BUDGET", -1):
            self.assertIn("not tried yet", self.core.handle({"action": "snooze", "id": iid}))
        self.assertEqual(self.items()[0]["stale_alarms"], ["w1"])
        self.core.handle({"action": "edit", "id": iid, "text": "y"})
        self.assertNotIn("stale_alarms", self.items()[0])

    def test_hermes_cli_is_pinned_to_the_profile(self):
        spec = importlib.util.spec_from_file_location("ha", ROOT / "core" / "hermes_alarms.py")
        ha = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ha)
        log = Path(self.tmp.name) / "argv.log"
        fake = Path(self.tmp.name) / "pinbin"
        fake.mkdir()
        (fake / "hermes").write_text(f'#!/bin/sh\necho "$*" >> {log}\necho cancelled\n')
        (fake / "hermes").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{fake}:{os.environ['PATH']}"}):
            ha.HermesAlarms(home=lambda: "/h").cancel("0123456789ab@/h/.hermes")
            ha.HermesAlarms(home=lambda: "/h").cancel("0123456789ab@/h/.hermes/profiles/work")
        lines = log.read_text().splitlines()
        self.assertTrue(lines[0].startswith("-p default wake cancel"), lines)
        self.assertTrue(lines[1].startswith("wake cancel"), lines)

    def test_untagged_alarm_is_looked_for_in_every_profile(self):
        spec = importlib.util.spec_from_file_location("ha", ROOT / "core" / "hermes_alarms.py")
        ha = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ha)
        root = Path(self.tmp.name) / "hroot"
        (root / "profiles" / "work").mkdir(parents=True)  # no config.yaml: Hermes still runs cron/wake here
        log = Path(self.tmp.name) / "u.log"
        env = self.fake_hermes(f'echo "$HERMES_HOME" >> {log}\n'
                               f'[ "$HERMES_HOME" = "{root}/profiles/work" ] && echo cancelled || echo "no such wake"\n')
        with mock.patch.dict(os.environ, env):
            a = ha.HermesAlarms(home=lambda: str(root), cancel_only=True)
            self.assertIsNone(a.cancel("0123456789ab"))
            self.assertEqual(log.read_text().split(), [str(root), f"{root}/profiles/work"])
        env = self.fake_hermes("echo 'wake is not a hermes command' >&2; exit 1\n")
        with mock.patch.dict(os.environ, env):
            self.assertIsNotNone(a.cancel("0123456789ab"))  # can't confirm: keep the id

    def test_reschedule_with_reminders_off_says_the_old_alarm_stands(self):
        alarms = FakeAlarms()
        self.core.configure(alarms=alarms)
        iid = self.add(remind_at="+30m")
        alarms.off = True
        self.assertIn("earlier alarm still stands", self.core.handle({"action": "edit", "id": iid, "remind_at": "+1h"}))

    def fake_hermes(self, body):
        fake = Path(self.tmp.name) / "fakebin"
        fake.mkdir(exist_ok=True)
        (fake / "hermes").write_text('#!/bin/sh\n[ "$1" = -p ] && shift 2\n' + body)
        (fake / "hermes").chmod(0o755)
        return {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}

    def test_hermes_alarms_cancel_in_the_profile_that_set_them(self):
        spec = importlib.util.spec_from_file_location("ha", ROOT / "core" / "hermes_alarms.py")
        ha = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ha)
        log = Path(self.tmp.name) / "h.log"
        env = self.fake_hermes(f'echo "$HERMES_HOME $*" >> {log}\n'
                               'case "$1 $2" in "wake add") echo "wake 0123456789ab at x: t";; '
                               '"wake cancel") [ "$HERMES_HOME" = /p/a ] && echo cancelled || echo "profile not found" >&2; exit 1;; esac\n')
        with mock.patch.dict(os.environ, env):
            a = ha.HermesAlarms(home=lambda: "/p/a")
            wid, _ = a.set(datetime(2026, 5, 12, 12, 0, tzinfo=timezone(timedelta(hours=9))), "x")
            self.assertEqual(wid, "0123456789ab@/p/a")
            self.assertIn("wake add 2026-05-12T12:00+09:00", log.read_text())  # the zone travels with the time
            b = ha.HermesAlarms(home=lambda: "/p/b", cancel_only=True)
            self.assertIsNone(b.cancel(wid))
            self.assertEqual(log.read_text().splitlines()[-1].split()[0], "/p/a")
            self.assertEqual(b.cancel("0123456789ab"), "profile not found")

    def test_bin_cancels_in_hermes_home_not_store_parent(self):
        fake = Path(self.tmp.name) / "fakebin"
        fake.mkdir()
        log = Path(self.tmp.name) / "hermes.log"
        (fake / "hermes").write_text(f'#!/bin/sh\necho "$HERMES_HOME $*" >> {log}\necho cancelled\n')
        (fake / "hermes").chmod(0o755)
        self.dir.mkdir(parents=True)
        when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="minutes")
        (self.dir / "open.json").write_text(json.dumps([{"id": "abcd", "text": "t", "owner": "me", "created": when,
                                                          "when": when, "context": "c", "wake_id": "0123456789ab"}]))
        env = {**self.env, "PATH": f"{fake}:{os.environ['PATH']}"}
        r = self.run_bin("done", "abcd", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(log.read_text().split()[0], self.env["HERMES_HOME"])


class DueList(Store):
    def test_sorted_by_instant_across_offsets(self):
        now = datetime.now(timezone.utc)
        items = []
        for n in range(6):
            t = (now + timedelta(hours=2 + n)).isoformat(timespec="minutes")
            items.append({"id": f"{n:04x}", "text": f"later{n}", "owner": "me", "created": t, "when": t, "context": "c"})
        early = (now + timedelta(hours=1)).astimezone(timezone(timedelta(hours=9))).isoformat(timespec="minutes")
        items.append({"id": "eeee", "text": "earliest", "owner": "me", "created": early, "when": early, "context": "c"})
        self.dir.mkdir(parents=True)
        (self.dir / "open.json").write_text(json.dumps(items))
        text, _ = self.core.due_now()
        self.assertIn("earliest", text)

    def test_bad_max_tokens_falls_back(self):
        self.add()
        self.core.configure(setting=lambda k: "abc" if k == "max_tokens" else None)
        self.assertIsNotNone(self.core.due_now()[0])
        r = self.run_bin("hook", "text", env={**self.env, "AGENDA_MAX_TOKENS": "abc"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_output_stays_within_budget(self):
        for n in range(8):
            self.add(f"item {n} " + "x" * 100)
        self.core.configure(setting=lambda k: "80" if k == "max_tokens" else None)
        self.assertLessEqual(len(self.core.due_now()[0]), 80 * 4)

    def test_snoozed_item_coming_back_is_fresh(self):
        iid = self.add()
        self.assertTrue(self.core.due_now("s")[1])
        self.assertFalse(self.core.due_now("s")[1])
        self.core.handle({"action": "snooze", "id": iid, "until": "+30m"})
        self.assertEqual(self.core.due_now("s"), (self.core.CLEARED, True))
        self.assertEqual(self.core.due_now("s"), (None, False))
        self.core.handle({"action": "edit", "id": iid, "when": "+1h"})
        items = self.items()
        items[0].pop("snooze_until")
        (self.dir / "open.json").write_text(json.dumps(items))
        self.assertTrue(self.core.due_now("s")[1])

    def test_snooze_that_ended_between_turns_is_fresh(self):
        iid = self.add()
        self.assertTrue(self.core.due_now("s")[1])
        items = self.items()
        items[0]["snooze_until"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        (self.dir / "open.json").write_text(json.dumps(items))
        seen = json.loads((self.dir / "seen.json").read_text())
        seen["s"]["t"] -= 60
        (self.dir / "seen.json").write_text(json.dumps(seen))
        self.assertTrue(self.core.due_now("s")[1])

    def test_new_session_with_nothing_due_says_nothing(self):
        self.assertEqual(self.core.due_now("fresh"), (None, False))

    def test_parallel_hooks_keep_every_session(self):
        self.add()
        with ThreadPoolExecutor(16) as ex:
            list(ex.map(lambda n: self.run_bin("hook", "text", f"s{n}"), range(40)))
        self.assertEqual(len(json.loads((self.dir / "seen.json").read_text())), 40)


class Runner(Store):
    def mcp(self, *msgs):
        r = self.run_bin("mcp", stdin="".join(m if isinstance(m, str) else json.dumps(m) for m in msgs).replace("}{", "}\n{") + "\n")
        return [json.loads(l) for l in r.stdout.splitlines()]

    def test_mcp_survives_bad_messages(self):
        out = self.mcp("null\n", "not json\n",
                       {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "agenda", "arguments": {"action": "add", "text": 5}}},
                       "\n", {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(out[0]["error"]["code"], -32600)
        self.assertEqual(out[1]["error"]["code"], -32700)
        self.assertTrue(out[2]["result"]["isError"])
        self.assertEqual(out[3], {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_mcp_errors(self):
        out = self.mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2099-01-01"}},
                       "\n", {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "other"}},
                       "\n", {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "agenda", "arguments": {"action": "done", "id": "zzzz"}}})
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual(out[1]["error"]["code"], -32602)
        self.assertTrue(out[2]["result"]["isError"])

    def test_mcp_checks_the_envelope_and_answers_batches(self):
        batch = [{"jsonrpc": "2.0", "id": 7, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/x"},
                 {"jsonrpc": "2.0", "id": 8, "method": "ping"}]
        out = self.mcp({"id": 1, "method": "tools/call", "params": {"name": "agenda", "arguments": {"action": "list"}}},
                       "\n", {"jsonrpc": "2.0", "id": {"x": 1}, "method": "ping"},
                       "\n", {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": 17},
                       "\n", batch,
                       "\n", {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                       "\n", batch)
        self.assertEqual(out[0]["error"]["code"], -32600)
        self.assertEqual(out[1]["error"]["code"], -32600)
        self.assertEqual(out[2]["error"]["code"], -32602)
        self.assertEqual(out[3]["error"]["code"], -32600)
        self.assertEqual([r["id"] for r in out[5]], [7, 8])

    def test_cli_rejects_unknown_and_reserved_options(self):
        self.assertNotEqual(self.run_bin("list", "--action", "drop").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when", "+1h", "--context", "c", "--typo").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when").returncode, 0)
        self.assertNotEqual(self.run_bin("add", "x", "--when", "+2h", "--context", "--typo").returncode, 0)
        self.assertEqual(self.run_bin("add", "x", "--when", "+1h", "--context", "c").returncode, 0)

    def test_call_exit_codes(self):
        self.assertEqual(self.run_bin("call", '{"action": "list", "project": "personal"}').returncode, 0)
        self.assertEqual(self.run_bin("call", '{"action": "list"}').returncode, 1)  # in the plugin folder: project unknown
        self.assertEqual(self.run_bin("call", '{"action": "done", "id": "zzzz"}').returncode, 1)
        self.assertEqual(self.run_bin("call", "{").returncode, 1)

    def test_hook_replies(self):
        self.add("due soon")
        r = self.run_bin("hook", "claude", stdin=json.dumps({"session_id": "c1", "hook_event_name": "UserPromptSubmit"}))
        self.assertIn("due soon", json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"])
        r = self.run_bin("hook", "claude", stdin=json.dumps({"session_id": "c1", "hook_event_name": "UserPromptSubmit"}))
        self.assertEqual(r.stdout, "")
        r = self.run_bin("hook", "copilot", stdin=json.dumps({"sessionId": "p1"}))
        self.assertIn("due soon", json.loads(r.stdout)["additionalContext"])
        r = self.run_bin("hook", "agy", stdin=json.dumps({"conversationId": "a1"}))
        self.assertIn("due soon", json.loads(r.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])
        r = self.run_bin("hook", "cursor", stdin=json.dumps({"conversation_id": "u1"}))
        self.assertIn("due soon", json.loads(r.stdout)["additional_context"])


def git(cwd, *args):
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   cwd=cwd, check=True, capture_output=True)


class Projects(Store):
    def setUp(self):
        super().setUp()
        base = Path(self.tmp.name).resolve()
        self.a, self.b = base / "work" / "alpha", base / "work" / "beta"
        for d, url in ((self.a, "git@github.com:me/Alpha.git"), (self.b, None)):
            (d / "src").mkdir(parents=True)
            git(d, "init", "-q")
            if url:
                git(d, "remote", "add", "origin", url)
        self.A, self.B = self.core.project_of(self.a), self.core.project_of(self.b)

    def test_project_is_the_repo_by_remote_else_folder(self):
        self.assertEqual(self.A[:4], ("project", "github.com/me/alpha", "Alpha", str(self.a)))
        self.assertEqual(self.B[:3], ("project", str(self.b), "beta"))
        self.assertEqual(self.core.project_of(self.a / "src"), self.A)  # a subfolder is the same project
        clone = Path(self.tmp.name).resolve() / "elsewhere" / "alpha-copy"
        clone.mkdir(parents=True)
        git(clone, "init", "-q")
        git(clone, "remote", "add", "origin", "https://github.com/me/alpha")
        self.assertEqual(self.core.project_of(clone).key, self.A.key)  # https and ssh clones share a list
        git(self.b, "commit", "-q", "--allow-empty", "-m", "x")
        wt = Path(self.tmp.name).resolve() / "beta-wt"
        git(self.b, "worktree", "add", "-q", str(wt))
        self.assertEqual(self.core.project_of(wt), self.B)  # a worktree is its repo
        plain = Path(self.tmp.name).resolve() / "notes"
        plain.mkdir()
        self.assertEqual(self.core.project_of(plain)[:3], ("project", str(plain), "notes"))
        for none in (Path.home(), "/", Path(self.tmp.name) / "missing"):
            self.assertEqual(self.core.project_of(none), self.core.GLOBAL)

    def fill(self):
        self.add("alpha task", scope=self.A)
        self.add("beta task", scope=self.B)
        self.add("buy milk")
        self.add("alpha later", when="+3d", scope=self.A)

    def add(self, text="t", when="+1h", scope=None, **kw):
        out = self.core.handle({"action": "add", "text": text, "when": when, "context": "c", **kw}, scope=scope)
        self.assertTrue(out.startswith("added ["), out)
        return out[7:11]

    def test_global_and_project_share_one_view_by_default(self):
        self.fill()
        text, _ = self.core.due_now("s", scope=self.A)
        self.assertIn("Alpha + global: 2 due", text)
        for out in (text, self.core.handle({"action": "list"}, scope=self.A)):
            self.assertIn("(Alpha) alpha task", out)
            self.assertIn("(global) buy milk", out)
            self.assertNotIn("beta", out)
        self.assertNotIn("alpha later", text)
        self.assertNotIn("milk", self.core.handle({"action": "list", "project": "alpha"}, scope=self.A))
        for alias in ("global", "personal", "none"):
            out = self.core.handle({"action": "list", "project": alias}, scope=self.A)
            self.assertIn("milk", out)
            self.assertNotIn("Alpha", out)

    def test_a_project_can_show_only_its_own_items(self):
        self.fill()
        text, _ = self.core.due_now("s", scope=self.A, show_global=False)
        self.assertIn("alpha task", text)
        self.assertNotIn("beta", text)
        self.assertNotIn("milk", text)
        self.assertTrue(text.startswith("[agenda] Alpha: 1 due"), text)
        out = self.core.handle({"action": "list"}, scope=self.A, show_global=False)
        self.assertIn("alpha later", out)
        self.assertNotIn("milk", out)
        self.assertNotIn("personal", out)  # nothing about other lists

    def test_personal_view_counts_projects(self):
        self.fill()
        text, _ = self.core.due_now("h")
        self.assertIn("buy milk", text)
        self.assertNotIn("alpha task", text)
        self.assertIn("Also due in projects: Alpha 1, beta 1", text)
        out = self.core.handle({"action": "list"})
        self.assertIn("Projects: Alpha 2, beta 1 open", out)
        self.assertNotIn("alpha task", out)

    def test_only_project_items_due_gives_one_count_line_then_unchanged(self):
        self.add("alpha task", scope=self.A)
        text, fresh = self.core.due_now("h")
        self.assertTrue(fresh)
        self.assertTrue(text.startswith("[agenda] nothing global due; due within 24h in projects: Alpha 1"), text)
        text, fresh = self.core.due_now("h")
        self.assertFalse(fresh)
        self.assertIn("unchanged", text)

    def test_ids_work_from_any_project(self):
        iid = self.add("beta task", scope=self.B)
        self.assertTrue(self.core.handle({"action": "done", "id": iid}, scope=self.A).startswith("done"))

    def test_project_argument(self):
        self.fill()
        out = self.core.handle({"action": "list", "project": "all"})
        self.assertIn("(Alpha) alpha task", out)
        self.assertIn("(beta) beta task", out)
        out = self.core.handle({"action": "list", "project": "alpha"})  # by name, as Hermes would ask
        self.assertIn("alpha later", out)
        self.assertNotIn("milk", out)
        out = self.core.handle({"action": "list", "project": str(self.b / "src")}, scope=self.A)  # by path
        self.assertIn("beta task", out)
        self.assertNotIn("alpha", out)
        self.assertTrue(self.core.handle({"action": "add", "text": "x", "when": "+1h", "context": "c", "project": "all"}).startswith("error"))
        self.assertTrue(self.core.handle({"action": "list", "project": "/no/such/dir"}).startswith("error"))
        iid = self.add("move me", scope=self.A)
        self.core.handle({"action": "edit", "id": iid, "project": "personal"})
        self.assertIn("move me", self.core.handle({"action": "list"}))

    def test_a_project_named_by_hand_joins_the_repo(self):
        self.add("from hermes", project="Alpha")  # no Alpha items yet: a name-only project
        self.add("from hermes 2", project="gamma")
        self.assertIn("from hermes", self.core.handle({"action": "list"}, scope=self.A))
        self.assertNotIn("from hermes 2", self.core.handle({"action": "list"}, scope=self.A))

    def test_search_covers_every_project(self):
        iid = self.add("alpha task", scope=self.A)
        self.core.handle({"action": "done", "id": iid, "note": "ok"}, scope=self.A)
        self.assertIn("done (Alpha): alpha task", self.core.handle({"action": "search", "query": "alpha"}))
        self.assertEqual(self.core.handle({"action": "search", "query": "alpha", "project": "personal"}), "no archived match")

    def test_hooks_use_the_agents_working_directory(self):
        self.fill()
        cases = [("claude", {"session_id": "c", "cwd": str(self.a / "src")}, lambda o: o["hookSpecificOutput"]["additionalContext"]),
                 ("copilot", {"sessionId": "p", "workingDirectory": str(self.a)}, lambda o: o["additionalContext"]),
                 ("agy", {"conversationId": "g", "cwd": str(ROOT), "workspacePaths": [str(self.a)]},
                  lambda o: o["injectSteps"][0]["systemMessage"]["systemMessage"]),
                 ("cursor", {"conversation_id": "u", "workspace_roots": [f"file://{self.a}"]}, lambda o: o["additional_context"])]
        for host, data, get in cases:
            text = get(json.loads(self.run_bin("hook", host, stdin=json.dumps(data)).stdout))
            self.assertIn("alpha task", text, host)
            self.assertIn("(global) buy milk", text, host)
            self.assertNotIn("beta task", text, host)
        out = self.run_bin("hook", "text", "--cwd", str(self.b)).stdout
        self.assertIn("beta task", out)
        self.assertNotIn("alpha", out)

    def test_cli_and_call_default_to_the_current_project(self):
        self.fill()
        r = subprocess.run([sys.executable, str(BIN), "list"], cwd=self.b, capture_output=True, text=True, env=self.env)
        self.assertIn("beta task", r.stdout)
        self.assertIn("(global) buy milk", r.stdout)
        r = self.run_bin("call", '{"action": "list"}', env={**self.env, "AGENDA_PROJECT": str(self.a)})
        self.assertIn("alpha task", r.stdout)
        self.assertNotIn("beta", r.stdout)

    def test_global_setting_follows_cli_hooks_and_mcp(self):
        self.fill()
        env = {**self.env, "AGENDA_PROJECT": str(self.a)}
        self.assertIn("show_global on", self.run_bin("config", "show_global").stdout)
        self.assertEqual(self.run_bin("config", "show_global", "off").returncode, 0)
        self.assertIn("show_global off", self.run_bin("status", env=env).stdout)
        for result in (self.run_bin("hook", "text", env=env).stdout,
                       self.run_bin("list", env=env).stdout,
                       self.rpc([self.tool(action="list")], env=env)[-1]["result"]["content"][0]["text"]):
            self.assertIn("alpha task", result)
            self.assertNotIn("milk", result)
        self.assertNotIn("milk", self.run_bin("hook", "text").stdout)  # unknown folder
        self.assertIn("milk", self.run_bin("list", "--global", env=env).stdout)
        self.assertIn("milk", self.run_bin("list", env={**env, "AGENDA_SHOW_GLOBAL": "1"}).stdout)
        self.assertNotEqual(self.run_bin("config", "show_global", "typo").returncode, 0)
        self.assertEqual(self.run_bin("config", "show_global", "on").returncode, 0)
        self.assertIn("milk", self.run_bin("hook", "text", env=env).stdout)

    def test_global_switches_moves_and_quick_capture(self):
        env = {**self.env, "AGENDA_PROJECT": str(self.a)}
        self.assertEqual(self.run_bin("add", "groceries", "--global", env=env).returncode, 0)
        iid = self.items()[0]["id"]
        self.assertNotIn("project", self.items()[0])
        self.assertIn("groceries", self.run_bin("list", "--global").stdout)
        self.assertNotIn("groceries", self.run_bin("hook", "text", env=env).stdout)
        self.assertEqual(self.run_bin("edit", iid, "--project", str(self.a), "--when", "+1h").returncode, 0)
        self.assertIn("groceries", self.run_bin("hook", "text", env=env).stdout)
        self.assertNotIn("groceries", self.run_bin("list", "--global").stdout)
        self.assertEqual(self.run_bin("edit", iid, "--global").returncode, 0)
        self.assertIn("groceries", self.run_bin("list", "--global").stdout)
        self.assertNotEqual(self.run_bin("add", "bad", "--all").returncode, 0)
        self.assertNotEqual(self.run_bin("list", "--global", "--project", "alpha").returncode, 0)
        self.assertEqual(len(self.items()), 1)

    def test_discovery_and_ambiguous_labels(self):
        self.fill()
        twin = self.core.Scope("project", "github.com/you/alpha", "alpha")
        iid = self.add("twin", scope=twin)
        self.core.handle({"action": "snooze", "id": iid})
        out = self.run_bin("projects").stdout
        self.assertIn("global: 1 open", out)
        self.assertIn("github.com/me/alpha: 2 open, 1 due", out)
        self.assertIn("github.com/you/alpha: 1 open, 0 due", out)
        all_items = self.run_bin("list", "--all").stdout
        for label in ("(github.com/you/alpha) twin", "(github.com/me/alpha) alpha task", "(global) buy milk"):
            self.assertIn(label, all_items)
        self.assertIn("projects", self.core.SCHEMA["parameters"]["properties"]["action"]["enum"])

    def test_scoped_archive_search_including_closed_only_twins(self):
        for scope, text in ((self.A, "my work"), (self.core.Scope("project", "github.com/you/alpha", "alpha"), "your work"),
                            (self.core.GLOBAL, "shared work")):
            iid = self.add(text, scope=scope)
            self.core.handle({"action": "done", "id": iid})
        search = {"action": "search", "query": "work"}
        result = self.core.handle(search, scope=self.A)
        self.assertIn("my work", result)
        self.assertIn("shared work", result)
        self.assertNotIn("your work", result)
        self.assertNotIn("shared work", self.core.handle(search, scope=self.A, show_global=False))
        self.assertIn("your work", self.core.handle({**search, "project": "all"}, scope=self.A))
        self.assertIn("several projects", self.core.handle({**search, "project": "alpha"}))

    def test_each_list_gets_a_turn_with_a_large_backlog(self):
        for n in range(9):
            self.add(f"global {n}")
        self.add("next project task", when="+5h", scope=self.A)
        text = self.core.due_now(scope=self.A)[0]
        self.assertIn("(Alpha) next project task", text)
        self.assertIn("(global) global 0", text)
        self.assertEqual(text.count("- ["), 5)

    def test_many_projects_keep_the_hook_small(self):
        for n in range(50):
            self.add("work", project=f"project-{n}")
        self.core.configure(setting=lambda k: "80" if k == "max_tokens" else None)
        for _ in range(2):
            self.assertLessEqual(len(self.core.due_now()[0]), 320)
            self.add("global task")

    def test_a_hook_with_multiple_projects_never_assumes_the_process_folder(self):
        self.fill()
        env = {**self.env, "AGENDA_PROJECT": str(self.a)}
        roots = [str(self.a), str(self.b)]
        raw = json.dumps({"workspace_roots": roots})
        out = self.run_bin("hook", "cursor", stdin=raw, env=env).stdout
        self.assertIn("buy milk", out)
        self.assertNotIn("alpha task", out)
        self.assertNotIn("beta task", out)
        env["AGENDA_SHOW_GLOBAL"] = "off"
        self.assertEqual(json.loads(self.run_bin("hook", "cursor", stdin=raw, env=env).stdout), {})

    def test_a_global_named_repo_still_has_its_own_list(self):
        repo = self.core.Scope("project", "example.org/me/global", "global")
        self.add("repo task", scope=repo)
        self.add("personal task", project="global")
        out = self.run_bin("list", "--all").stdout
        self.assertIn("(example.org/me/global) repo task", out)
        self.assertIn("(global) personal task", out)
        self.assertNotIn("repo task", self.run_bin("list", "--global").stdout)

    def test_relative_time_and_display_use_the_same_day(self):
        zone = timezone(timedelta(hours=9))
        now = datetime(2026, 2, 1, 22, 0, tzinfo=zone)
        other = datetime(2026, 2, 1, 16, 0, tzinfo=timezone.utc)
        self.assertEqual(self.core._rel(other, now), "tomorrow")

    def test_mcp_edit_cannot_move_a_task_to_an_unknown_current_project(self):
        iid = self.add("leave here", scope=self.A)
        roots = self.roots(f"file://{self.a}", f"file://{self.b}")
        env = {**self.env, "AGENDA_PROJECT": str(Path.home())}
        out = self.rpc([self.INIT, self.READY, roots, self.tool(action="edit", id=iid, project=".")], env=env)
        self.assertTrue(out[-1]["result"]["isError"])
        self.assertIn("cwd", out[-1]["result"]["content"][0]["text"])
        self.assertEqual(self.items()[0]["project"], self.A.key)
        result = self.run_bin("call", json.dumps({"action": "edit", "id": iid, "text": "still here"}))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.items()[0]["project"], self.A.key)

    def test_mcp_multiple_projects_ask_for_cwd_without_guessing(self):
        roots = self.roots(f"file://{self.a}", f"file://{self.b}")
        out = self.rpc([self.INIT, self.READY, roots, self.tool(), self.tool(3, cwd=str(self.b))])
        self.assertTrue(out[-2]["result"]["isError"])
        self.assertIn("cwd", out[-2]["result"]["content"][0]["text"])
        self.assertIn("to beta", out[-1]["result"]["content"][0]["text"])
        self.assertEqual(len(self.items()), 1)
        out = self.rpc([self.INIT, self.READY, self.roots(f"file://{self.a}", f"file://{self.a}/src"),
                        self.tool(), {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"}, self.tool(3)])
        self.assertIn("to Alpha", out[-3]["result"]["content"][0]["text"])
        self.assertTrue(out[-1]["result"]["isError"])

    def test_mcp_asks_the_client_for_its_roots(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {"roots": {}}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": "agenda-roots-1", "result": {"roots": [{"uri": f"file://{self.a}", "name": "a"}]}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "agenda", "arguments": {"action": "add", "text": "via mcp", "when": "+1h", "context": "c"}}}]
        r = self.run_bin("mcp", stdin="\n".join(json.dumps(m) for m in msgs) + "\n")
        out = [json.loads(l) for l in r.stdout.splitlines()]
        self.assertEqual(out[1], {"jsonrpc": "2.0", "id": "agenda-roots-1", "method": "roots/list"})
        self.assertIn("to Alpha", out[2]["result"]["content"][0]["text"])
        self.assertEqual(self.items()[0]["project"], "github.com/me/alpha")

    def test_tool_description_says_whether_to_pass_project(self):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        ask = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}

        def desc(env=None, caps=None):
            i = json.loads(json.dumps(init))
            if caps:
                i["params"]["capabilities"] = caps
            r = self.run_bin("mcp", stdin=json.dumps(i) + "\n" + json.dumps(ask) + "\n", env=env)
            return json.loads(r.stdout.splitlines()[-1])["result"]["tools"][0]["description"]
        self.assertIn("pass `cwd` = the absolute path", desc())  # started in the plugin folder, as Codex does
        self.assertIn("here Alpha, by default", desc(env={**self.env, "AGENDA_PROJECT": str(self.a)}))
        roots = desc(caps={"roots": {}})
        self.assertIn("don't pass `project`", roots)
        self.assertNotIn("absolute path", roots)
        self.assertNotIn("absolute path", self.core.SCHEMA["description"])  # Hermes: personal, by name

    ADD = {"action": "add", "text": "x", "when": "+1h", "context": "c"}

    def test_a_tool_that_cant_tell_the_project_asks_for_it(self):
        def call(args):
            return subprocess.run([sys.executable, str(BIN), "call", json.dumps(args)], cwd=ROOT, capture_output=True, text=True, env=self.env)
        r = call(self.ADD)  # in its own plugin folder, as Codex starts it: nothing says where the agent works
        self.assertEqual(r.returncode, 1)
        self.assertIn("pass `project`", r.stdout)
        self.assertFalse((self.dir / "open.json").exists())  # not quietly filed under personal
        self.assertIn("to Alpha", call({**self.ADD, "project": str(self.a)}).stdout)
        self.assertIn("(global)", call({**self.ADD, "project": "personal"}).stdout)
        iid = self.items()[0]["id"]
        self.assertIn("done", call({"action": "done", "id": iid}).stdout)  # ids need no project

    def rpc(self, msgs, cwd=None, env=None):
        r = subprocess.run([sys.executable, str(BIN), "mcp"], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                           capture_output=True, text=True, env=env or self.env, cwd=cwd or ROOT, timeout=30)
        self.assertEqual(r.stderr, "")
        return [json.loads(l) for l in r.stdout.splitlines()]

    INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {"roots": {}}}}
    READY = {"jsonrpc": "2.0", "method": "notifications/initialized"}

    def tool(self, n=2, **args):
        return {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": "agenda", "arguments": {**self.ADD, **args}}}

    def roots(self, *uris, n=1):
        return {"jsonrpc": "2.0", "id": f"agenda-roots-{n}", "result": {"roots": [{"uri": u} for u in uris]}}

    def test_roots_that_never_come_or_make_no_sense_dont_file_items_as_personal(self):
        for reply in ([], [self.roots()], [{"jsonrpc": "2.0", "id": "agenda-roots-1", "result": {"roots": 123}}],
                      [{"jsonrpc": "2.0", "id": "agenda-roots-1", "error": {"code": -1, "message": "no"}}],
                      [self.roots("vscode-remote://ssh-remote+box/repo")]):
            out = self.rpc([self.INIT, self.READY, *reply, self.tool()])
            self.assertIn("pass `project`", out[-1]["result"]["content"][0]["text"], reply)
            self.assertTrue(out[-1]["result"]["isError"])
        self.assertFalse((self.dir / "open.json").exists())

    def test_roots_details(self):
        spaced = self.a.parent / "my repo"
        spaced.mkdir()
        out = self.rpc([self.INIT, self.READY, self.roots("vscode-remote://box/x", "file://" + str(spaced).replace(" ", "%20")), self.tool()])
        self.assertIn("to my repo", out[-1]["result"]["content"][0]["text"])  # the first root that is a real folder
        out = self.rpc([self.INIT, self.READY, self.roots(f"file://localhost{self.a}"),
                        {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"}, self.roots(f"file://{self.b}", n=2), self.tool()])
        self.assertEqual([m["id"] for m in out if m.get("method") == "roots/list"], ["agenda-roots-1", "agenda-roots-2"])
        self.assertIn("to beta", out[-1]["result"]["content"][0]["text"])

    def test_a_batch_still_asks_for_roots(self):
        init = json.loads(json.dumps(self.INIT))
        init["params"]["protocolVersion"] = "2025-03-26"
        r = subprocess.run([sys.executable, str(BIN), "mcp"], capture_output=True, text=True, env=self.env, cwd=ROOT,
                           input=json.dumps(init) + "\n" + json.dumps([self.READY, {"jsonrpc": "2.0", "id": 2, "method": "ping"}]) + "\n")
        out = [json.loads(l) for l in r.stdout.splitlines()]
        self.assertEqual(out[1], [{"jsonrpc": "2.0", "id": 2, "result": {}}])
        self.assertEqual(out[2]["method"], "roots/list")

    def test_a_project_setting_that_says_nothing_doesnt_hide_the_real_one(self):
        for bogus in ("${workspaceFolder}", str(self.a / "gone"), str(Path.home())):
            out = self.rpc([self.INIT, self.READY, self.roots(f"file://{self.a}"), self.tool()],
                           env={**self.env, "AGENDA_PROJECT": bogus})
            self.assertIn("to Alpha", out[-1]["result"]["content"][0]["text"], bogus)
        out = self.rpc([self.INIT, self.tool()], cwd=self.b, env={**self.env, "AGENDA_PROJECT": "${workspaceFolder}"})
        self.assertIn("to beta", out[-1]["result"]["content"][0]["text"])  # falls back to where the server runs

    def test_hooks_survive_odd_input(self):
        self.add("alpha task", scope=self.A)
        for raw in ("null", "[]", "7", '"x"'):
            r = self.run_bin("hook", "claude", stdin=raw)
            self.assertEqual((r.returncode, r.stderr), (0, ""), raw)
        r = self.run_bin("hook", "agy", stdin=json.dumps({"conversationId": "c", "workspacePaths": str(self.a)}))
        self.assertIn("alpha task", r.stdout)  # a folder sent as a plain string, not a list
        r = self.run_bin("hook", "gemini", stdin=json.dumps({"session_id": "g", "cwd": str(self.a)}))
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["hookEventName"], "BeforeAgent")

    def test_a_name_first_used_in_hermes_and_the_repo_are_one_project(self):
        self.add("from hermes", project="Alpha")
        self.add("from the agent", scope=self.A)
        for name in ("Alpha", "alpha", "github.com/me/alpha"):
            out = self.core.handle({"action": "list", "project": name})
            self.assertIn("from hermes", out, name)
            self.assertIn("from the agent", out, name)
        self.assertIn("Projects: Alpha 2 open", self.core.handle({"action": "list"}))
        self.assertIn("to Alpha", self.core.handle({**self.ADD, "project": "Alpha"}))
        self.assertEqual(self.items()[-1]["project"], "github.com/me/alpha")

    def test_a_repo_that_gains_a_remote_keeps_its_items(self):
        self.add("before the remote", scope=self.B)
        git(self.b, "remote", "add", "origin", "https://example.com/me/beta.git")
        now = self.core.project_of(self.b)
        self.assertEqual((now.key, now.alt), ("example.com/me/beta", str(self.b)))
        self.assertIn("before the remote", self.core.handle({"action": "list"}, scope=now))
        self.assertIn("before the remote", self.core.due_now("s", scope=now)[0])
        self.add("after the remote", scope=now)  # a write moves the old items onto the remote's key
        self.assertEqual({i["project"] for i in self.items()}, {"example.com/me/beta"})
        out = self.core.handle({"action": "list", "project": "beta"})
        self.assertIn("before the remote", out)
        self.assertIn("after the remote", out)

    def test_a_folder_that_is_gone_still_names_its_list(self):
        plain = Path(self.tmp.name).resolve() / "scratch"
        plain.mkdir()
        self.add("left behind", scope=self.core.project_of(plain))
        plain.rmdir()
        self.assertIn("left behind", self.core.handle({"action": "list", "project": str(plain)}))
        self.assertTrue(self.core.handle({"action": "list", "project": "/no/such/dir"}).startswith("error"))

    def test_remote_forms(self):
        key = self.core._remote_key
        same = ["git@host.com:org/repo.git", "git@host.com:/org/repo.git", "ssh://git@host.com/org/repo.git",
                "https://host.com/org/repo", "https://user@Host.com:8443/org/Repo.GIT/"]
        self.assertEqual({key(u) for u in same}, {"host.com/org/repo"})
        self.assertEqual(key("C:/work/repo"), "C:/work/repo")  # a drive letter isn't a host
        self.assertEqual(key("file:///srv/git/repo.git"), "/srv/git/repo")
        self.assertNotEqual(key("../upstream", "/a/one"), key("../upstream", "/b/two"))  # relative to each repo
        (self.b / ".git" / "config").write_text('[remote "origin"]\n\turl = "https://github.com/me/Quoted.git" ; mine\n')
        self.assertEqual(self.core.project_of(self.b)[:3], ("project", "github.com/me/quoted", "Quoted"))
        (self.b / ".git" / "config").write_text('[remote "origin"]\n\turl = https://github.com/me/plain.git # mine\n')
        self.assertEqual(self.core.project_of(self.b).key, "github.com/me/plain")

    def test_worktrees_of_a_bare_repo_are_one_project(self):
        base = Path(self.tmp.name).resolve()
        git(self.b, "commit", "-q", "--allow-empty", "-m", "x")
        git(base, "clone", "-q", "--bare", str(self.b), "bare.git")
        git(base / "bare.git", "remote", "remove", "origin")
        git(base / "bare.git", "worktree", "add", "-q", str(base / "wt1"))
        git(base / "bare.git", "worktree", "add", "-q", "-b", "two", str(base / "wt2"))
        one, two = self.core.project_of(base / "wt1"), self.core.project_of(base / "wt2")
        self.assertEqual(one, two)
        self.assertEqual(one[:3], ("project", str(base / "bare.git"), "bare"))
        self.assertEqual(self.core.project_of(base / "bare.git"), one)

    def test_what_the_counts_show_can_be_asked_for(self):
        twin = self.core.Scope("project", "github.com/you/alpha", "alpha")
        self.add("due soon", scope=self.A)
        self.add("due later", when="+3d", scope=twin)
        text, _ = self.core.due_now("h")
        self.assertIn("github.com/me/alpha 1", text)  # the other Alpha isn't due, but the name alone would be unclear
        self.assertTrue(self.core.handle({**self.ADD, "project": "alpha"}).startswith("error: several projects"))  # which one?
        self.add("by hand", when="+2d", scope=self.core.Scope("project", "alpha", "alpha"))  # named by hand before either repo was used
        out = self.core.handle({"action": "list"})
        self.assertIn("alpha 1, github.com/me/alpha 1, github.com/you/alpha 1", out)
        only = self.core.handle({"action": "list", "project": "alpha"})
        self.assertIn("by hand", only)
        self.assertNotIn("due soon", only)
        self.assertTrue(self.core.handle({"action": "list", "project": "Alph"}).startswith("agenda empty"))

    def test_a_gone_folder_by_any_spelling(self):
        plain = Path(self.tmp.name).resolve() / "scratch"
        plain.mkdir()
        self.add("left behind", scope=self.core.project_of(plain))
        plain.rmdir()
        for spelling in (f"{plain}/", f"file://{plain}", f"file://localhost{plain}"):
            self.assertIn("left behind", self.core.handle({"action": "list", "project": spelling}), spelling)

    def test_file_urls(self):
        self.assertEqual(self.core.path_of("file://localhost/srv/my%20repo"), "/srv/my repo")
        self.assertIsNone(self.core.path_of("file://other-box/tmp"))  # another machine's folder isn't ours
        self.assertEqual(self.core._remote_key("file://localhost/srv/git/repo.git", "/work/x"), "/srv/git/repo")

    def test_a_workspace_that_isnt_on_this_machine(self):
        # the server runs in a folder left over from before; the client now works somewhere remote
        for reply in (self.roots("vscode-remote://ssh-remote+box/repo"), self.roots()):
            out = self.rpc([self.INIT, self.READY, reply, self.tool()], cwd=self.b)
            self.assertIn("pass `project`", out[-1]["result"]["content"][0]["text"])
        out = self.rpc([self.INIT, self.READY, self.tool()], cwd=self.b)  # no answer yet: where it runs is the best guess
        self.assertIn("to beta", out[-1]["result"]["content"][0]["text"])
        self.add("alpha task", scope=self.A)
        r = self.run_bin("hook", "agy", stdin=json.dumps({"conversationId": "c", "workspacePaths": ["vscode-remote://box/x", str(self.a)]}))
        self.assertIn("alpha task", r.stdout)  # the first folder that is one, not just the first entry

    def test_a_repo_called_personal_can_still_be_asked_for(self):
        odd = Path(self.tmp.name).resolve() / "work" / "personal"
        odd.mkdir()
        git(odd, "init", "-q")
        git(odd, "remote", "add", "origin", "https://github.com/me/personal.git")
        self.add("in the odd repo", scope=self.core.project_of(odd))
        self.add("alpha task", scope=self.A)
        twin = self.core.Scope("project", "github.com/you/alpha", "alpha")
        self.add("twin task", scope=twin)
        out = self.core.handle({"action": "list"})
        self.assertIn("github.com/me/personal 1", out)  # shown by key: `personal` would mean the personal list
        self.assertIn("github.com/me/alpha 1", out)     # two repos share a name: keys tell them apart
        self.assertIn("in the odd repo", self.core.handle({"action": "list", "project": "github.com/me/personal"}))
        iid = self.items()[1]["id"]
        self.assertTrue(self.core.handle({"action": "done", "id": iid, "project": "alpha"}).startswith("done"))  # an unclear name doesn't block an id

    def test_two_repos_of_one_name_each_keep_to_their_own(self):
        twin = self.core.Scope("project", "github.com/you/alpha", "alpha")
        self.add("first repo's task", scope=self.A)
        self.add("second repo's task", scope=twin)
        self.add("named by hand", scope=self.core.Scope("project", "alpha", "alpha"))
        self.assertIn("alpha 1, github.com/me/alpha 1, github.com/you/alpha 1", self.core.handle({"action": "list"}))
        for out in (self.core.handle({"action": "list", "project": "github.com/me/alpha"}),
                    self.core.handle({"action": "list"}, scope=self.A), self.core.due_now("s", scope=self.A)[0]):
            self.assertIn("first repo's task", out)
            self.assertNotIn("named by hand", out)  # the counts show it as a list of its own: so it is one
            self.assertNotIn("second repo's task", out)
        self.assertIn("named by hand", self.core.handle({"action": "list", "project": "alpha"}))

    def test_a_gone_folder_reached_through_a_link(self):
        base = Path(self.tmp.name).resolve()
        (base / "real").mkdir()
        (base / "link").symlink_to(base / "real")
        (base / "real" / "scratch").mkdir()
        self.add("left behind", scope=self.core.project_of(base / "link" / "scratch"))
        (base / "real" / "scratch").rmdir()
        self.assertIn("left behind", self.core.handle({"action": "list", "project": str(base / "link" / "scratch")}))

    def test_a_remote_on_another_machine_is_one_project_from_every_clone(self):
        key = self.core._remote_key
        self.assertEqual(key("file://Other-Host/srv/git/repo.git", "/work/x"), "other-host/srv/git/repo")
        self.assertEqual(key("file://other-host/srv/git/repo.git", "/work/y"), "other-host/srv/git/repo")

    LIST = {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}

    def test_a_client_that_names_no_folder_is_told_to_pass_the_project(self):
        for reply in (self.roots(), self.roots("vscode-remote://ssh-remote+box/repo")):
            out = self.rpc([self.INIT, self.READY, reply, self.LIST, self.tool()], cwd=self.b)
            self.assertIn("pass `cwd` = the absolute path", out[-2]["result"]["tools"][0]["description"])  # what its calls will need
            self.assertIn("pass `project`", out[-1]["result"]["content"][0]["text"])
        out = self.rpc([self.INIT, self.READY, self.LIST])  # not answered yet: the tool will know per call
        self.assertIn("don't pass `project`", out[-1]["result"]["tools"][0]["description"])

    def test_a_client_that_refuses_the_roots_question_still_has_its_folder(self):
        refuse = {"jsonrpc": "2.0", "id": "agenda-roots-1", "error": {"code": -32601, "message": "Method not found"}}
        out = self.rpc([self.INIT, self.READY, refuse, self.LIST, self.tool()], cwd=self.b)
        self.assertIn("here beta,", out[-2]["result"]["tools"][0]["description"])
        self.assertIn("to beta", out[-1]["result"]["content"][0]["text"])


FAKE_CLI = r"""#!/usr/bin/env python3
# Stands in for `claude` / `codex`: logs each call and keeps `mcp add/remove` in the file the real CLI uses.
import json, os, re, sys
from pathlib import Path
home, name, args = Path(os.environ["HOME"]), Path(sys.argv[0]).name, sys.argv[1:]
if args[:2] != ["mcp", "list"] and not (name == "codex" and "list" in args[:3]):  # a question, not a change: the log is of what was done
    with open(home / "calls.log", "a") as f:
        f.write(name + " " + " ".join(args) + "\n")
if args[:1] == ["mcp"] and name == "claude":
    f = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else home / ".claude.json"
    d = json.loads(f.read_text()) if f.exists() else {}
    if args[1] == "add":
        d.setdefault("mcpServers", {})["agenda"] = {"command": args[args.index("--") + 1], "args": args[args.index("--") + 2:]}
        flags = args[:args.index("--")]  # as the real one: the entry is written afresh, with only the env passed now
        env = dict(flags[i + 1].split("=", 1) for i, a in enumerate(flags) if a == "-e")
        d["mcpServers"]["agenda"].update({"env": env} if env else {})
    elif args[1] == "remove":
        d.get("mcpServers", {}).pop("agenda", None)
    f.write_text(json.dumps(d))
if args[:1] == ["plugin"] and name == "claude":
    # As the real one: the plugin manager's own files, under CLAUDE_CONFIG_DIR or ~/.claude
    d = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    def load(f):
        try:
            return json.loads(f.read_text()) if f.exists() else {}
        except ValueError:
            return None  # settings with comments: the plugin's own files still change
    installed, known, settings = d / "plugins/installed_plugins.json", d / "plugins/known_marketplaces.json", d / "settings.json"
    if args[1] == "uninstall":
        scope = args[args.index("-s") + 1] if "-s" in args else "user"
        data = load(installed)
        here = lambda e: e.get("scope", "user") == scope and (scope == "user" or e.get("projectPath") == os.getcwd())
        left = [e for e in data.get("plugins", {}).get(args[2], []) if not here(e)]
        if len(left) == len(data.get("plugins", {}).get(args[2], [])):
            sys.exit(f'Failed to uninstall plugin "{args[2]}": Plugin "{args[2]}" not found in installed plugins')
        data["plugins"][args[2]] = left
        if not left:
            del data["plugins"][args[2]]
        installed.write_text(json.dumps(data))
        if load(settings):
            st = load(settings)
            st.get("enabledPlugins", {}).pop(args[2], None)
            settings.write_text(json.dumps(st))
    elif args[1:3] == ["marketplace", "remove"]:
        data = load(known)
        if args[3] not in data:
            sys.exit(f"Marketplace '{args[3]}' not found")
        del data[args[3]]
        known.write_text(json.dumps(data))
        plugins = load(installed) or {}  # whatever was installed from it goes too, at every scope
        plugins["plugins"] = {k: v for k, v in plugins.get("plugins", {}).items() if not k.endswith("@" + args[3])}
        installed.write_text(json.dumps(plugins))
        if load(settings):
            st = load(settings)
            st.get("extraKnownMarketplaces", {}).pop(args[3], None)
            settings.write_text(json.dumps(st))
    sys.exit(0)
if args[:1] == ["plugin"] and name == "codex":
    # As the real one: plugins and marketplaces live in config.toml; --json lists are objects
    f = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
    t = f.read_text() if f.exists() else ""
    table = lambda head: re.compile(re.escape(head) + r"\n(?:(?!\[).*\n?)*")
    plugin, market = table('[plugins."agenda@hermes-agenda"]'), table("[marketplaces.hermes-agenda]")
    if args[1:2] == ["list"]:
        print(json.dumps({"installed": [{"pluginId": "agenda@hermes-agenda", "enabled": "enabled = true" in t}] if plugin.search(t) else [], "available": []}))
    elif args[1:3] == ["marketplace", "list"]:
        root = {"root": os.environ["FAKE_CODEX_MARKET_ROOT"]} if os.environ.get("FAKE_CODEX_MARKET_ROOT") else {}
        print(json.dumps({"marketplaces": [{"name": "hermes-agenda", **root}] if market.search(t) else []}))
    elif args[1] == "remove":
        if not plugin.search(t):
            sys.exit("Error: plugin not installed")
        f.write_text(plugin.sub("", t))
    elif args[1:3] == ["marketplace", "remove"]:
        if not market.search(t):
            sys.exit("Error: marketplace not found")
        f.write_text(market.sub("", t))
    sys.exit(0)
if args[:2] == ["mcp", "list"] and name == "codex":
    # `codex mcp list --json`: Codex's own reading of its config, which the test supplies; without
    # it this is a Codex too old to have the command
    if "FAKE_CODEX_LIST" not in os.environ:
        sys.exit("error: unrecognized subcommand 'list'")
    # run inside a project, the real one adds what that project's own .codex/config.toml has
    print(os.environ.get("FAKE_CODEX_PROJECT_LIST") if os.getcwd() != "/" and "FAKE_CODEX_PROJECT_LIST" in os.environ else os.environ["FAKE_CODEX_LIST"])
    sys.exit(0)
if args[:1] == ["mcp"] and name == "codex":
    f = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
    t = f.read_text() if f.exists() else ""
    t = re.sub(r"\[mcp_servers\.agenda(?:\.\w+)?\]\n(?:(?!\[).*\n?)*", "", t)  # the entry and its env, as the real one
    if args[1] == "add":
        t += '[mcp_servers.agenda]\ncommand = "%s"\nargs = %s\n' % (args[args.index("--") + 1], json.dumps(args[args.index("--") + 2:]))
    f.parent.mkdir(exist_ok=True)
    f.write_text(t)
state = home / (name + ".state.json")  # the plugin managers below keep their state here
st = json.loads(state.read_text()) if state.exists() else {}
rc = 0
if os.environ.get("FAKE_FAIL") and (name + " " + " ".join(args)).startswith(os.environ["FAKE_FAIL"]):
    print("boom")
    sys.exit(1)
if name == "pi":
    # As the real one: a local source is kept relative to Pi's agent folder (a folder inside it as a
    # bare name, no ./), `list` prints the folder beneath a source only while it exists, and `remove`
    # wants the path the package was installed by.
    base = Path(os.environ.get("PI_CODING_AGENT_DIR") or home / ".pi" / "agent")
    pk = st.setdefault("pkgs", [])
    remote = lambda src: bool(re.match(r"(npm|git|https?|ssh):", src))
    full = lambda src: src if remote(src) else os.path.normpath(os.path.join(base, src))
    if args[:1] == ["install"]:
        src = args[1] if remote(args[1]) else os.path.relpath(args[1], base)
        if src not in pk:
            pk.append(src)
    elif args[:1] == ["remove"]:
        st["pkgs"] = [p for p in pk if full(p) != args[1]]
        if len(st["pkgs"]) == len(pk):
            print("No matching package found for " + args[1])
            rc = 1
    elif args[:1] == ["list"]:
        lines = []
        for src in pk:
            lines.append("  " + src)
            if remote(src):
                lines.append("    " + str(base / "git" / src.split(":")[-1]))
            elif os.path.exists(full(src)):
                lines.append("    " + full(src))
        print("User packages:\n" + "\n".join(lines) if pk else "No packages installed.")
if name == "agy" and args[:1] == ["plugin"]:
    # As the real one: it keeps a copy under ~/.gemini/config/plugins/<name>, and an install replaces
    # whatever plugin had that name.
    copy = Path(os.environ.get("FAKE_AGY_DIR") or home / ".gemini" / "config" / "plugins") / "agenda"
    if "--json" in args and os.environ.get("FAKE_AGY_OLD"):
        sys.exit("error: unknown flag: --json")
    if args[1] == "install":
        st["on"] = True
        (copy / "core").mkdir(parents=True, exist_ok=True)
        if (Path(args[2]) / "core" / "agenda.py").exists():
            (copy / "core" / "agenda.py").write_text("")
        elif (copy / "core" / "agenda.py").exists():
            (copy / "core" / "agenda.py").unlink()
    elif args[1] == "uninstall":
        st["on"] = False
        if (copy / "core" / "agenda.py").exists():
            (copy / "core" / "agenda.py").unlink()
    elif args[1] == "list" and "--json" in args:
        print(json.dumps([{"name": "agenda", "enabled": True, "version": "1.2.0", "source": "antigravity", "path": str(copy)}] if st.get("on") else []))
    elif args[1] == "list":
        print("Installed plugins:\n- agenda (enabled, 1.2.0)\n    Source:     antigravity" if st.get("on") else "No plugins installed.")
if name == "copilot" and args[:1] == ["plugin"]:
    # As Copilot CLI 1.0.124: one marketplace per name; a plugin from a local marketplace is "live"
    # (listed, switched off, as soon as the marketplace is added; uninstall only disables it; it
    # goes when its marketplace does, and isn't listed while the folder is missing); `install
    # <folder>` is the older direct install, with no marketplace; --json on both lists.
    rest, js, force = [a for a in args[1:] if a not in ("--json", "--force")], "--json" in args, "--force" in args
    mk, pl = st.get("market"), st.get("plugin")
    gone = bool(mk) and mk.startswith("Local") and not os.path.exists(mk[7:])
    if js and os.environ.get("FAKE_COPILOT_OLD"):
        sys.stderr.write("error: unknown option '--json'\n")
        sys.exit(1)
    if rest[:2] == ["marketplace", "add"]:
        if mk:
            print('Failed to add marketplace: Marketplace "hermes-agenda" already registered')
            rc = 1
        else:
            st["market"] = ("Local: " if rest[2].startswith("/") else "GitHub: ") + rest[2]
            if rest[2].startswith("/"):
                st["plugin"] = "disabled"
    elif rest[:2] == ["marketplace", "remove"]:
        if not mk:
            rc = 1
        elif mk.startswith("Local") and not os.path.exists(mk[7:]) and not force:
            print("Failed to remove marketplace: Cannot verify marketplace dependents: Local marketplace path does not exist: " + mk[7:])
            rc = 1  # a marketplace it can no longer read only goes with --force
        else:
            if mk.startswith("Local") or force:
                st.pop("plugin", None)
            st.pop("market", None)
    elif rest[:2] == ["marketplace", "list"]:
        if js:
            print(json.dumps(([{"name": "hermes-agenda", "source": mk, "isDefault": False}] if mk else [])
                             + [{"name": "my-hermes-agenda", "source": "Local: /somebody/elses", "isDefault": False}]
                             + [{"name": "awesome-copilot", "source": "GitHub: github/awesome-copilot", "isDefault": True}]))
        else:
            print("Included with GitHub Copilot:\n  ◆ awesome-copilot (GitHub: github/awesome-copilot)"
                  + "\n\nRegistered marketplaces:\n  • my-hermes-agenda (Local: /somebody/elses)"
                  + ("\n  • hermes-agenda (%s)" % mk if mk else ""))
    elif rest[:1] == ["install"] and "@" not in rest[1]:
        st["direct"] = True  # it keeps its own copy of the folder
        copy = home / ".copilot" / "installed-plugins" / "_direct" / (Path(rest[1]).name + "-c8725344")
        (copy / "core").mkdir(parents=True, exist_ok=True)
        if (Path(rest[1]) / "core" / "agenda.py").exists():
            (copy / "core" / "agenda.py").write_text("")
    elif rest[:1] == ["uninstall"] and "@" not in rest[1]:
        rc = 0 if st.pop("direct", None) else 1
    elif rest[:1] == ["install"]:
        rc = 0 if mk else 1
        if mk:
            st["plugin"] = "enabled"
    elif rest[:1] in (["enable"], ["disable"]) and "@" not in rest[1] and st.get("direct"):
        st["direct"] = rest[0] + "d"
    elif rest[:1] in (["enable"], ["disable"]):
        rc = 0 if pl else 1
        if pl:
            st["plugin"] = rest[0] + "d"
    elif rest[:1] == ["uninstall"]:
        rc = 0 if pl else 1
        if pl and mk and mk.startswith("Local"):
            st["plugin"] = "disabled"
        else:
            st.pop("plugin", None)
    elif rest[:1] == ["list"]:
        live = bool(mk) and mk.startswith("Local")
        if gone:
            sys.stderr.write("Warning: Local marketplace path does not exist: %s\n" % mk[7:])
            pl = None
        if js:
            print(json.dumps([{"name": "computer-use", "enabled": False, "source": "builtin", "marketplace": "", "version": "0.1"},
                              {"name": "agenda", "enabled": False, "source": "builtin", "marketplace": "", "version": "0.1"}]
                             + ([{"name": "agenda", "enabled": st["direct"] != "disabled", "source": "installed", "marketplace": "", "version": "1.2.0"}] if st.get("direct") else [])
                             + ([{"name": "agenda", "enabled": pl == "enabled", "source": "live" if live else "installed",
                                  "marketplace": "hermes-agenda", "version": "1.2.0"}] if pl else [])))
        else:
            off = "" if pl == "enabled" else " [disabled]"
            print("Built-in plugins:\n  • computer-use (v0.1.102) [disabled]\n  • agenda (v0.1) [disabled]"
                  + ("\n\nLive Plugins (loaded from a local marketplace directory, never copied):\n  • agenda@hermes-agenda (v1.2.0) (%s)\n      from %s" % (pl, mk[7:])
                     if pl and live else "")
                  + ("\n\nInstalled plugins:" if st.get("direct") or (pl and not live) else "")
                  + ("\n  • agenda (v1.2.0)" + (" [disabled]" if st.get("direct") == "disabled" else "") if st.get("direct") else "")
                  + ("\n  • agenda@hermes-agenda (v1.2.0)" + off if pl and not live else ""))
state.write_text(json.dumps(st))
sys.exit(rc)
"""


class SetupCase(unittest.TestCase):
    """A throwaway home with stand-in `claude` and `codex` CLIs on PATH."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve()
        (self.home / "bin").mkdir()
        for name in ("claude", "codex"):
            (self.home / "bin" / name).write_text(FAKE_CLI)
            (self.home / "bin" / name).chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": f"{self.home / 'bin'}:{os.path.dirname(sys.executable)}:/usr/bin:/bin"}

    def tearDown(self):
        self.tmp.cleanup()

    def agenda(self, *args, bin=BIN, **env):
        return subprocess.run([sys.executable, str(bin), *args], capture_output=True, text=True, env={**self.env, **env},
                              cwd=self.home, timeout=60, stdin=subprocess.DEVNULL)  # never a terminal, wherever the tests run

    def fake(self, *names):
        for name in names:
            (self.home / "bin" / name).write_text(FAKE_CLI)
            (self.home / "bin" / name).chmod(0o755)

    def cli(self, name, *args):
        return subprocess.run([str(self.home / "bin" / name), *args], capture_output=True, text=True, env=self.env).stdout

    def calls(self):
        log = self.home / "calls.log"
        return log.read_text() if log.exists() else ""

    def read(self, rel):
        return json.loads((self.home / rel).read_text())

    def write(self, rel, data):
        (self.home / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.home / rel).write_text(data if isinstance(data, str) else json.dumps(data))

    def ours(self, data):
        return [h for groups in data.get("hooks", {}).values() for g in groups
                for h in [g] + g.get("hooks", []) if "bin/agenda" in h.get("command", "")]

    def wired_once(self, *clones):
        """Note folders as clones setup once wired, the way setup itself does."""
        self.write(".local/state/agenda/clones", "".join(f"{c}\n" for c in clones))

    def clone(self, name):
        dst = self.home / "share" / name
        for part in ("bin", "core", "adapters"):
            shutil.copytree(ROOT / part, dst / part, ignore=shutil.ignore_patterns("__pycache__"))
        return dst

    def inst(self):
        """core/install.py as a module, for the parts that are easier to ask directly."""
        spec = importlib.util.spec_from_file_location("agenda_install_test", ROOT / "core" / "install.py")
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        return inst


class Setup(SetupCase):
    def test_setup_wires_found_agents_and_keeps_everything_else(self):
        mine = {"model": "opus", "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
        self.write(".claude/settings.json", mine)
        self.write(".gemini/settings.json", {"theme": "dark", "mcpServers": {"other": {"command": "x"}}})
        self.write(".codeium/windsurf/mcp_config.json", {})
        r = self.agenda("setup", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        claude = self.read(".claude/settings.json")
        self.assertEqual(claude["model"], "opus")
        self.assertEqual(claude["hooks"]["UserPromptSubmit"][0], mine["hooks"]["UserPromptSubmit"][0])
        self.assertIn(f"{BIN} hook claude", json.dumps(claude))
        self.assertEqual(self.read(".claude.json")["mcpServers"]["agenda"]["command"], str(BIN))
        self.assertIn("hook codex", json.dumps(self.read(".codex/hooks.json")))
        self.assertIn('[mcp_servers.agenda]', (self.home / ".codex/config.toml").read_text())
        gemini = self.read(".gemini/settings.json")
        self.assertEqual((gemini["theme"], gemini["mcpServers"]["other"]), ("dark", {"command": "x"}))
        self.assertEqual(gemini["mcpServers"]["agenda"], {"command": str(BIN), "args": ["mcp"]})
        self.assertIn("hook gemini", json.dumps(gemini["hooks"]["BeforeAgent"]))
        self.assertIn("agenda", self.read(".codeium/windsurf/mcp_config.json")["mcpServers"])
        self.assertFalse((self.home / ".cursor").exists())  # not found, not touched
        backup = self.home / ".local/state/agenda/backups/.claude__settings.json.orig"
        self.assertEqual(json.loads(backup.read_text()), mine)
        d = self.agenda("doctor")
        self.assertEqual(d.returncode, 0, d.stdout)
        self.assertRegex(d.stdout, r"claude\s+wired")
        self.assertRegex(d.stdout, r"codex\s+wired")

    def test_setup_discloses_global_visibility_and_a_temporary_path_is_a_warning(self):
        clone = self.clone("temporary")
        plan = self.agenda("setup", "--dry-run", "--agent", "claude", bin=clone / "bin/agenda")
        self.assertIn("config show_global off", plan.stdout)
        doctor = self.agenda("doctor", "--agent", "claude", bin=clone / "bin/agenda")
        self.assertEqual(doctor.returncode, 0, doctor.stdout)
        if str(clone).startswith("/tmp/"):
            self.assertIn("warning: this copy lives in", doctor.stdout)

    def test_setup_twice_adds_nothing_twice(self):
        self.write(".claude/settings.json", {})
        self.agenda("setup", "--yes")
        self.agenda("setup", "--yes")
        self.assertEqual(len(self.ours(self.read(".claude/settings.json"))), 1)
        self.assertEqual(len(self.ours(self.read(".codex/hooks.json"))), 1)

    def test_uninstall_takes_out_only_ours(self):
        mine = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}
        self.write(".claude/settings.json", mine)
        self.write(".cursor/mcp.json", {"mcpServers": {"other": {"command": "x"}}})
        self.agenda("setup", "--yes")
        self.assertIn("agenda", self.read(".cursor/mcp.json")["mcpServers"])
        r = self.agenda("uninstall", "--yes")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.read(".claude/settings.json"), mine)
        self.assertNotIn("agenda", self.read(".claude.json")["mcpServers"])
        self.assertEqual(self.read(".codex/hooks.json"), {})
        self.assertNotIn("agenda", (self.home / ".codex/config.toml").read_text())
        self.assertEqual(self.read(".cursor/mcp.json"), {"mcpServers": {"other": {"command": "x"}}})
        self.assertEqual(self.read(".cursor/hooks.json"), {"version": 1})
        self.assertIn("nothing to remove", self.agenda("uninstall", "--yes").stdout)

    def test_a_file_that_isnt_plain_json_is_left_alone(self):
        self.write(".cursor/mcp.json", '{ // mine\n "mcpServers": {} }')
        r = self.agenda("setup", "--yes", "--agent", "cursor")
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't plain JSON", r.stdout)
        self.assertEqual((self.home / ".cursor/mcp.json").read_text(), '{ // mine\n "mcpServers": {} }')

    def test_dry_run_and_no_terminal_change_nothing(self):
        self.write(".claude/settings.json", {})
        self.assertIn("UserPromptSubmit hook", self.agenda("setup", "--dry-run").stdout)
        self.assertIn("--yes", self.agenda("setup").stdout)  # stdin isn't a terminal: asks for --yes
        self.assertEqual(self.read(".claude/settings.json"), {})
        self.assertFalse((self.home / "calls.log").exists())

    def test_existing_plugins_are_respected(self):
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {"agenda@hermes-agenda": [{}]}})
        self.write(".codex/config.toml", '[plugins."agenda@hermes-agenda"]\nenabled = true\n')
        self.agenda("setup", "--yes")
        self.assertFalse((self.home / ".claude/settings.json").exists())  # the plugin already has the hook
        self.assertIn("hook codex", json.dumps(self.read(".codex/hooks.json")))  # Codex plugins can't carry one
        log = self.home / "calls.log"
        self.assertNotIn("codex mcp add", log.read_text() if log.exists() else "")  # the plugin has the tool
        self.assertRegex(self.agenda("doctor").stdout, r"codex\s+wired\s+every turn \(tool from the plugin\)")
        (self.home / ".codex/config.toml").write_text('[plugins."agenda@hermes-agenda"]\nenabled = true\n'
                                                      f'[mcp_servers.agenda]\ncommand = "{BIN}"\nargs = ["mcp"]\n')
        self.assertIn("two copies of the tool", self.agenda("doctor").stdout)

    def test_doctor_notices_a_moved_clone(self):
        self.wired_once("/gone")
        self.write(".claude/settings.json", {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/gone/bin/agenda hook claude"}]}]}})
        r = self.agenda("doctor", "--agent", "claude")
        self.assertEqual(r.returncode, 1)
        self.assertIn("/gone/bin/agenda, which is gone", r.stdout)
        self.agenda("setup", "--yes", "--agent", "claude")
        self.assertEqual(len(self.ours(self.read(".claude/settings.json"))), 1)  # the stale entry was replaced

    def test_unknown_agent(self):
        self.assertEqual(self.agenda("setup", "--agent", "nope").returncode, 2)

    def test_gemini_hook_reply(self):
        store = self.home / "store"
        env = {**self.env, "AGENDA_DIR": str(store)}
        subprocess.run([sys.executable, str(BIN), "add", "due soon", "--when", "+1h", "--context", "c"], env=env, cwd=self.home, check=True, capture_output=True)
        r = subprocess.run([sys.executable, str(BIN), "hook", "gemini"], input=json.dumps(
            {"session_id": "g", "cwd": str(self.home), "hook_event_name": "BeforeAgent"}), capture_output=True, text=True, env=env)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "BeforeAgent")
        self.assertIn("due soon", out["additionalContext"])

    def test_mcp_started_in_home_asks_for_the_project(self):
        r = subprocess.run([sys.executable, str(BIN), "mcp"], input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n",
                           capture_output=True, text=True, env={**self.env, "AGENDA_DIR": str(self.home / "s")}, cwd=self.home)
        self.assertIn("absolute path of your working directory", json.loads(r.stdout)["result"]["tools"][0]["description"])


class SetupSafety(SetupCase):
    HOOK = {"hooks": [{"type": "command", "command": "echo mine"}]}

    def test_a_linked_config_stays_a_link_and_keeps_its_permissions(self):
        self.write("dotfiles/claude.json", {"model": "opus"})
        (self.home / ".claude").mkdir()
        (self.home / ".claude/settings.json").symlink_to(self.home / "dotfiles/claude.json")
        self.write(".cursor/mcp.json", {"mcpServers": {"other": {"command": "x", "env": {"TOKEN": "secret"}}}})
        (self.home / ".cursor/mcp.json").chmod(0o600)
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "claude,cursor").returncode, 0)
        self.assertTrue((self.home / ".claude/settings.json").is_symlink())
        self.assertIn("hook claude", (self.home / "dotfiles/claude.json").read_text())  # written through the link
        self.assertEqual(stat.S_IMODE((self.home / ".cursor/mcp.json").stat().st_mode), 0o600)
        self.assertEqual([p.name for d in (".claude", ".cursor", "dotfiles") for p in (self.home / d).glob(".*tmp")], [])

    def test_read_only_and_dangling_configs_are_left_alone(self):
        self.write(".codeium/windsurf/mcp_config.json", {"mcpServers": {}})
        (self.home / ".codeium/windsurf/mcp_config.json").chmod(0o444)
        (self.home / ".kiro/settings").mkdir(parents=True)
        (self.home / ".kiro/settings/mcp.json").symlink_to(self.home / "nowhere.json")
        r = self.agenda("setup", "--yes", "--agent", "windsurf,kiro")
        self.assertEqual(r.returncode, 1)
        self.assertIn("read-only", r.stdout)
        self.assertIn("missing", r.stdout)
        self.assertEqual(self.read(".codeium/windsurf/mcp_config.json"), {"mcpServers": {}})
        self.assertTrue((self.home / ".kiro/settings/mcp.json").is_symlink())
        self.assertFalse((self.home / "nowhere.json").exists())

    def test_someone_elses_agenda_server_is_never_replaced(self):
        theirs = {"command": "/usr/local/bin/my-calendar-agenda", "args": []}
        self.write(".cursor/mcp.json", {"mcpServers": {"agenda": theirs}})
        self.write(".claude.json", {"mcpServers": {"agenda": theirs}})
        self.write(".codex/config.toml", "[mcp_servers.agenda]\ncommand = '/usr/local/bin/my-calendar-agenda'\n")
        r = self.agenda("setup", "--yes", "--agent", "claude,codex,cursor")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.count("isn't this one"), 3)
        self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"], theirs)
        self.assertEqual(self.read(".claude.json")["mcpServers"]["agenda"], theirs)
        self.assertNotIn("mcp", self.calls())  # no `mcp remove`, no `mcp add`
        for f in (".cursor/hooks.json", ".claude/settings.json", ".codex/hooks.json"):
            self.assertFalse((self.home / f).exists(), f)  # nothing half done either
        self.agenda("uninstall", "--yes", "--agent", "claude,codex,cursor")
        self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"], theirs)
        self.assertNotIn("mcp remove", self.calls())

    def test_another_program_called_agenda_isnt_ours_either(self):
        tool = self.home / "usr/local/bin/agenda"  # ends in bin/agenda, exists, and is nothing of ours
        self.write("usr/local/bin/agenda", "#!/bin/sh\n")
        for theirs in ({"command": str(tool), "args": ["--calendar"]}, {"command": str(tool), "args": ["mcp"]},
                       {"command": str(BIN), "args": ["serve"]}, {"command": str(BIN)},
                       {"command": "/opt/robin/agenda", "args": ["mcp"]},  # gone, and never was a .../bin/agenda
                       {"command": "bin/agenda", "args": ["mcp"]}):
            self.write(".cursor/mcp.json", {"mcpServers": {"agenda": theirs}})
            self.write(".claude.json", {"mcpServers": {"agenda": theirs}})
            self.assertEqual(self.agenda("setup", "--yes", "--agent", "claude,cursor").returncode, 1, theirs)
            self.agenda("uninstall", "--yes", "--agent", "claude,cursor")
            self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"], theirs)
            self.assertEqual(self.read(".claude.json")["mcpServers"]["agenda"], theirs)
        self.assertNotIn("mcp", self.calls())
        self.write(".codex/config.toml", f'[mcp_servers.agenda]\ncommand = "{tool}"\nargs = ["mcp"]\n[plugins."agenda@hermes-agenda"]\nenabled = true\n')
        self.assertNotIn("two copies", self.agenda("doctor", "--agent", "codex").stdout)  # their server isn't a second copy of ours

    def test_setup_repairs_what_doctor_complains_about(self):
        cmd = f"{BIN} hook claude"
        grouped = lambda c, **kw: {"hooks": [{"type": "command", "command": c, "timeout": 10, **kw}]}
        broken = {"a path that only ends like ours": {"UserPromptSubmit": [grouped("/old" + cmd)]},
                  "the flat shape": {"UserPromptSubmit": [{"command": cmd}]},
                  "the wrong event": {"Stop": [grouped(cmd)]},
                  "a field missing": {"UserPromptSubmit": [{"hooks": [{"command": cmd}]}]},
                  "there twice": {"UserPromptSubmit": [grouped(cmd), grouped(cmd)]}}
        self.agenda("setup", "--yes", "--agent", "claude")  # the server is there: only the hook is in question
        self.wired_once(ROOT, f"/old{ROOT}")
        for what, hooks in broken.items():
            self.write(".claude/settings.json", {"hooks": hooks})
            self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+(problem|partial)\s+\(hook: (?!missing)", what)
            self.agenda("setup", "--yes", "--agent", "claude")
            self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+wired", what)
            self.assertEqual(self.read(".claude/settings.json")["hooks"], {"UserPromptSubmit": [grouped(cmd)]}, what)

    def test_hooks_that_only_look_like_ours_are_left_alone(self):
        self.write("usr/local/bin/agenda", "#!/bin/sh\n")
        theirs = ['"${CLAUDE_PLUGIN_ROOT}/bin/agenda" hook claude',  # a plugin's own hook, from its manifest
                  "./bin/agenda hook cursor", "/opt/robin/agenda hook claude",
                  f"{self.home}/usr/local/bin/agenda hook claude",  # another program called agenda
                  f"my-notify && {BIN} hook claude", f"{BIN} hook claude; echo done", f"{BIN} hook claude --loud",
                  "/home/$USER/tools/bin/agenda hook claude", f"{BIN} hook text",
                  f"MSG=$(my-notify); {BIN} hook claude", f"FOO=1; {BIN} hook claude", f"FOO=1&& {BIN} hook claude",
                  f"FOO=1\n{BIN} hook claude", f"FOO=$(my-notify) {BIN} hook claude", f"FOO=`my-notify` {BIN} hook claude",
                  f"{BIN} hook claude | tee /tmp/log", f"{BIN} hook claude > /tmp/log", f"({BIN} hook claude)",
                  f"'{BIN} hook claude", "FOO=1; /old/clone/bin/agenda hook claude"]  # an open quote; a moved clone in a longer line
        mine = {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": c}]} for c in theirs]}}
        self.write(".claude/settings.json", mine)
        self.write(".cursor/hooks.json", {"version": 1, "hooks": {"sessionStart": [{"command": c} for c in theirs]}})
        self.write(".cursor/mcp.json", {})
        self.assertRegex(self.agenda("doctor", "--agent", "claude,cursor").stdout, r"claude\s+off\s*\n\s+cursor\s+off")
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "claude,cursor").returncode, 0)
        kept = [g["hooks"][0]["command"] for g in self.read(".claude/settings.json")["hooks"]["UserPromptSubmit"]]
        self.assertEqual(kept, theirs + [f"{BIN} hook claude"])
        self.assertEqual(self.agenda("doctor", "--agent", "claude,cursor").stdout.count(" wired"), 2)
        self.assertEqual(self.agenda("uninstall", "--yes", "--agent", "claude,cursor").returncode, 0)
        self.assertEqual(self.read(".claude/settings.json"), mine)
        self.assertEqual([h["command"] for h in self.read(".cursor/hooks.json")["hooks"]["sessionStart"]], theirs)

    def test_a_setting_in_front_that_looks_like_a_path(self):
        self.agenda("setup", "--yes", "--agent", "claude")
        data = self.read(".claude/settings.json")
        data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"] = f"OLD=/gone/bin/agenda {BIN} hook claude"
        self.write(".claude/settings.json", data)
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+wired")

    def test_our_server_reached_through_a_link_is_ours(self):
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/agenda").symlink_to(BIN)
        linked = {"command": str(self.home / ".local/bin/agenda"), "args": ["mcp"]}
        self.write(".cursor/mcp.json", {"mcpServers": {"agenda": linked}})
        self.write(".claude.json", {"mcpServers": {"agenda": linked}})
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "claude,cursor").returncode, 0)
        self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"], linked)
        self.assertNotIn("mcp", self.calls())  # nothing to add or replace
        self.assertEqual(self.agenda("doctor", "--agent", "claude,cursor").stdout.count(" wired"), 2)

    def test_one_unreadable_file_doesnt_hide_what_another_holds(self):
        self.agenda("setup", "--yes", "--agent", "claude,codex")
        self.write(".claude/settings.json", '// mine\n{"model": "opus"}\n')
        self.write(".codex/hooks.json", "// mine\n{}\n")
        d = self.agenda("doctor", "--agent", "claude,codex").stdout
        self.assertRegex(d, r"claude\s+partial")  # the server is still there, and still ours to remove
        self.assertRegex(d, r"codex\s+partial")
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {"agenda@hermes-agenda": [{"scope": "user"}]}})
        self.assertIn("two copies", self.agenda("doctor", "--agent", "claude").stdout)
        r = self.agenda("uninstall", "--yes", "--agent", "claude,codex")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("claude mcp remove", self.calls())
        self.assertIn("codex mcp remove", self.calls())
        self.assertEqual(self.read(".claude/plugins/installed_plugins.json"), {"plugins": {}})  # the plugin's copy goes too
        self.assertEqual((self.home / ".claude/settings.json").read_text(), '// mine\n{"model": "opus"}\n')

    def test_an_unreadable_file_we_are_in_fails_uninstall_after_the_rest_is_done(self):
        self.agenda("setup", "--yes", "--agent", "claude")
        text = "// mine\n" + (self.home / ".claude/settings.json").read_text()
        (self.home / ".claude/settings.json").write_text(text)
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+problem")
        r = self.agenda("uninstall", "--yes", "--agent", "claude")
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't plain JSON", r.stdout)
        self.assertIn("claude mcp remove", self.calls())  # what could be removed was
        self.assertEqual((self.home / ".claude/settings.json").read_text(), text)

    def test_uninstall_takes_out_codexs_own_plugin(self):
        mine = '[mcp_servers.other]\ncommand = "/usr/bin/other"\n\n'
        for plugin in ('[marketplaces.hermes-agenda]\nsource = "zzzubair/hermes-agenda"\n\n[plugins."agenda@hermes-agenda"]\nenabled = true\n',
                       '[plugins."agenda@hermes-agenda"]\nenabled = false\n'):  # switched off, it goes too
            self.write(".codex/config.toml", mine + plugin)
            r = self.agenda("uninstall", "--yes", "--agent", "codex")
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertRegex(r.stdout, r"codex\s+removed")
            self.assertEqual((self.home / ".codex/config.toml").read_text(), mine)
        self.assertIn("codex plugin remove agenda@hermes-agenda", self.calls())
        self.assertEqual(self.calls().count("codex plugin marketplace remove hermes-agenda"), 1)
        self.assertIn("nothing to remove", self.agenda("uninstall", "--yes", "--agent", "codex").stdout)

    def test_uninstall_leaves_codex_plugins_that_only_share_the_name(self):
        theirs = '[marketplaces.hermes-agenda]\nsource = "someone/calendar"\n\n[plugins."agenda@hermes-agenda"]\nenabled = true\n'
        cache = self.home / ".codex/plugins/cache/hermes-agenda/agenda/2.0.0"
        cache.mkdir(parents=True)  # Codex's copy of it, with no agenda core
        self.write(".codex/config.toml", theirs)
        self.assertRegex(self.agenda("doctor", "--agent", "codex").stdout, r"codex\s+off")
        r = self.agenda("uninstall", "--yes", "--agent", "codex")
        self.assertIn("nothing to remove", r.stdout)
        self.assertIn("left as is: agenda@hermes-agenda, which isn't this plugin", r.stdout)
        self.assertEqual((self.home / ".codex/config.toml").read_text(), theirs)
        shutil.rmtree(self.home / ".codex/plugins")
        root = self.home / "their-market"
        root.mkdir()  # a marketplace of that name whose folder isn't this repo
        self.write(".codex/config.toml", '[marketplaces.hermes-agenda]\nsource = "someone/calendar"\n')
        r = self.agenda("uninstall", "--yes", "--agent", "codex", FAKE_CODEX_MARKET_ROOT=str(root))
        self.assertIn("nothing to remove", r.stdout)
        self.assertIn(f"the hermes-agenda marketplace at {root}, which isn't this plugin's", r.stdout)
        self.assertNotIn("codex plugin", self.calls())

    def test_what_counts_as_a_leftover_of_ours(self):
        inst = self.inst()
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_STATE_HOME": str(self.home / "state")}):
            self.assertIsNone(inst._local("file://other-host/tmp/agenda"))  # another machine's folder
            self.assertEqual(inst._local("file://localhost/tmp/my%20agenda"), "/tmp/my agenda")
            self.assertFalse(inst._was_ours("/other/plugins/agenda"))  # missing, and merely called agenda
            self.assertTrue(inst._was_ours("/old/place/hermes-agenda"))
            self.write("state/agenda/clones", "/old/place/my-todo\n")
            self.assertTrue(inst._was_ours("/old/place/my-todo"))  # setup wired it once

    def test_a_moved_clone_is_followed(self):
        dst = self.clone("my-todo")
        self.write(".cursor/mcp.json", {})
        self.agenda("setup", "--yes", "--agent", "claude,cursor", bin=dst / "bin/agenda")
        moved = dst.rename(dst.parent / "my-todo-2")
        d = self.agenda("doctor", "--agent", "claude,cursor", bin=moved / "bin/agenda").stdout
        self.assertEqual(d.count("which is gone"), 4, d)  # both hooks and both servers, known from setup's own note
        self.agenda("setup", "--yes", "--agent", "claude,cursor", bin=moved / "bin/agenda")
        self.assertEqual(self.agenda("doctor", "--agent", "claude,cursor", bin=moved / "bin/agenda").stdout.count(" wired"), 2)
        self.assertEqual(len(self.ours(self.read(".claude/settings.json"))), 1)
        self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"]["command"], str(moved / "bin/agenda"))

    def test_a_moved_clone_keeps_what_they_set_on_the_server(self):
        dst = self.clone("my-todo")
        self.agenda("setup", "--yes", "--agent", "claude,codex", bin=dst / "bin/agenda")
        config = self.home / ".codex/config.toml"
        for quote in '"', "'":
            mine = ('[mcp_servers.agenda]\ncommand = %s%s%s  # the list\nargs = ["mcp"]\nstartup_timeout_sec = 99\n\n'
                    '[mcp_servers.agenda.env]\nAGENDA_DIR = "/data/agenda"\n' % (quote, dst / "bin/agenda", quote))
            config.write_text(mine)
            data = self.read(".claude.json")
            data["mcpServers"]["agenda"]["env"] = {"AGENDA_DIR": "/data/agenda", "TZ": "Europe/London"}
            self.write(".claude.json", data)
            was, dst = dst, dst.rename(dst.parent / (dst.name + "-moved"))
            log = self.calls()
            r = self.agenda("setup", "--yes", "--agent", "claude,codex", bin=dst / "bin/agenda")
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn("point the `agenda` server in ~/.codex/config.toml at this clone", r.stdout)
            self.assertEqual(config.read_text(), mine.replace(f"{quote}{was}/bin/agenda{quote}", f'"{dst}/bin/agenda"'))
            self.assertNotIn("codex mcp", self.calls()[len(log):])  # the entry is repointed, not written afresh
            self.assertEqual(self.read(".claude.json")["mcpServers"]["agenda"],
                             {"command": f"{dst}/bin/agenda", "args": ["mcp"], "env": {"AGENDA_DIR": "/data/agenda", "TZ": "Europe/London"}})
            self.assertEqual(self.agenda("doctor", "--agent", "claude,codex", bin=dst / "bin/agenda").stdout.count(" wired"), 2)

    def test_a_codex_server_that_is_switched_off(self):
        other = '[mcp_servers.other]\ncommand = "/usr/bin/other"\nenabled = false  # theirs, stays off\n\n'
        mine = other + '[mcp_servers.agenda]\ncommand = "%s"\nargs = ["mcp"]\nenabled = false\ntool_timeout_sec = 5\n' % BIN
        forms = [mine, mine.replace("enabled = false\ntool", '"enabled" = false\ntool')]
        if sys.version_info >= (3, 11):  # the 3.10 reader takes an inline entry for someone else's
            forms.append(other + '[mcp_servers]\nagenda = { command = "%s", args = ["mcp"], enabled = false }\n' % BIN)
        for text in forms:
            self.write(".codex/config.toml", text)
            (self.home / ".codex/hooks.json").unlink(missing_ok=True)
            self.agenda("setup", "--yes", "--agent", "codex", FAKE_FAIL="nothing")
            self.write(".codex/config.toml", text)
            d = self.agenda("doctor", "--agent", "codex")
            self.assertEqual(d.returncode, 1)
            self.assertRegex(d.stdout, r"codex\s+partial\s+\(the `agenda` server is switched off")
            r = self.agenda("setup", "--yes", "--agent", "codex")
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertIn("switch the `agenda` server back on", r.stdout)
            on = text[:len(other)] + re.sub(r'("?enabled"? = )false', r"\1true", text[len(other):])
            self.assertEqual((self.home / ".codex/config.toml").read_text(), on)
            self.assertRegex(self.agenda("doctor", "--agent", "codex").stdout, r"codex\s+wired")
        self.assertNotIn("codex mcp", self.calls())
        # words inside a string of theirs are not the setting
        text = '[mcp_servers.agenda]\ncommand = "%s"\nargs = ["mcp"]\nenv = { NOTE = """\nenabled = false\n""" }\n' % BIN
        self.write(".codex/config.toml", text)
        self.assertRegex(self.agenda("doctor", "--agent", "codex").stdout, r"codex\s+wired")
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "codex").returncode, 0)
        self.assertEqual((self.home / ".codex/config.toml").read_text(), text)

    def test_a_moved_clone_reached_through_their_link(self):
        dst = self.clone("my-todo")
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/agenda").symlink_to(dst / "bin/agenda")
        linked = {"command": str(self.home / ".local/bin/agenda"), "args": ["mcp"]}
        self.write(".cursor/mcp.json", {"mcpServers": {"agenda": linked}})
        self.agenda("setup", "--yes", "--agent", "cursor", bin=dst / "bin/agenda")
        self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"], linked)
        moved = dst.rename(dst.parent / "my-todo-2")  # their link now points at nothing, but still says where
        d = self.agenda("doctor", "--agent", "cursor", bin=moved / "bin/agenda").stdout
        self.assertEqual(d.count("which is gone"), 2, d)
        self.assertNotIn("in the way", d)
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "cursor", bin=moved / "bin/agenda").returncode, 0)
        self.assertRegex(self.agenda("doctor", "--agent", "cursor", bin=moved / "bin/agenda").stdout, r"cursor\s+wired")

    def test_without_setups_note_old_entries_are_pointed_out_not_touched(self):
        self.fake("pi", "opencode")
        dst = self.clone("my-todo")
        self.write(".cursor/mcp.json", {})
        agents = ("--agent", "cursor,pi,opencode")
        self.agenda("setup", "--yes", *agents, bin=dst / "bin/agenda")
        moved = dst.rename(dst.parent / "my-todo-2")
        lost = {"XDG_STATE_HOME": str(self.home / "elsewhere")}  # the note of what setup wired isn't there any more
        d = self.agenda("doctor", *agents, bin=moved / "bin/agenda", **lost).stdout
        self.assertNotIn("which is gone", d)  # can't be known to be ours
        self.assertIn(f"cursor       note: a hook in ~/.cursor/hooks.json runs {dst}/bin/agenda, which is missing", d)
        self.assertIn(f"opencode     note: the plugin list in ~/.config/opencode/opencode.json names {dst}, which is missing", d)
        self.assertIn(f"pi           note: Pi lists the package {dst}, which is missing", d)
        self.assertIn("remove it by hand", d)
        r = self.agenda("setup", "--yes", "--agent", "cursor", bin=moved / "bin/agenda", **lost)
        self.assertEqual(r.returncode, 1)  # the old server may be anyone's
        hooks = self.read(".cursor/hooks.json")
        u = self.agenda("uninstall", "--yes", *agents, bin=moved / "bin/agenda", **lost).stdout
        self.assertEqual(u.count(" note: "), 3, u)
        self.assertEqual(self.read(".cursor/hooks.json"), hooks)
        self.assertEqual(self.read(".config/opencode/opencode.json")["plugin"], [str(dst)])

    def test_setup_says_when_it_cant_keep_its_note(self):
        (self.home / ".codeium/windsurf").mkdir(parents=True)
        self.write("not-a-folder", "x")
        r = self.agenda("setup", "--yes", "--agent", "windsurf", XDG_STATE_HOME=str(self.home / "not-a-folder"))
        self.assertIn("couldn't write", r.stdout)
        self.assertIn("remove its old entries by hand", r.stdout)
        self.assertRegex(r.stdout, r"windsurf\s+done")
        self.assertNotIn("couldn't write", self.agenda("setup", "--yes", "--agent", "windsurf").stdout)

    def test_another_tools_agenda_that_has_since_gone_is_not_a_moved_clone(self):
        tool = self.home / "other-calendar/bin/agenda"  # was another program; uninstalled since, its entries left behind
        theirs = {"command": str(tool), "args": ["mcp"]}
        hook = {"hooks": {"sessionStart": [{"command": f"{tool} hook cursor"}]}, "version": 1}
        self.write(".cursor/mcp.json", {"mcpServers": {"agenda": theirs}})
        self.write(".cursor/hooks.json", hook)
        self.write(".claude.json", {"mcpServers": {"agenda": theirs}})
        self.assertNotIn("which is gone", self.agenda("doctor", "--agent", "claude,cursor").stdout)
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "claude,cursor").returncode, 1)
        self.agenda("uninstall", "--yes", "--agent", "claude,cursor")
        self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"], theirs)
        self.assertEqual(self.read(".cursor/hooks.json"), hook)
        self.assertEqual(self.read(".claude.json")["mcpServers"]["agenda"], theirs)
        self.assertNotIn("mcp", self.calls())

    def test_their_own_settings_on_our_server_stay(self):
        self.write(".cursor/mcp.json", {"mcpServers": {"agenda": {"command": str(BIN), "args": ["mcp"], "env": {"AGENDA_DIR": "/x"}}}})
        self.agenda("setup", "--yes", "--agent", "cursor")
        self.assertEqual(self.read(".cursor/mcp.json")["mcpServers"]["agenda"]["env"], {"AGENDA_DIR": "/x"})

    def test_a_folder_that_cant_be_written_means_nothing_is(self):
        self.write("dotfiles/hooks.json", {})
        (self.home / ".cursor").mkdir()
        (self.home / ".cursor/hooks.json").symlink_to(self.home / "dotfiles/hooks.json")
        (self.home / ".cursor").chmod(0o555)
        try:
            self.assertEqual(self.agenda("setup", "--yes", "--agent", "cursor").returncode, 1)
        finally:
            (self.home / ".cursor").chmod(0o755)
        self.assertEqual(self.read("dotfiles/hooks.json"), {})
        self.write(".codeium/windsurf/mcp_config.json", {})
        self.agenda("setup", "--yes", "--agent", "windsurf")
        (self.home / ".codeium/windsurf/mcp_config.json").chmod(0o444)
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "windsurf").returncode, 0)  # already right: nothing to write

    def test_a_removal_that_fails_says_so(self):
        self.fake("agy")
        self.agenda("setup", "--yes", "--agent", "claude,agy")
        r = self.agenda("uninstall", "--yes", "--agent", "agy", FAKE_FAIL="agy plugin uninstall")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"antigravity\s+failed")
        (self.home / "bin/claude").unlink()  # the CLI that would remove the server is gone
        r = self.agenda("uninstall", "--yes", "--agent", "claude")
        self.assertEqual(r.returncode, 1)
        self.assertIn("claude mcp remove -s user agenda", r.stdout)
        self.assertNotRegex(r.stdout, r"claude\s+removed")

    def test_config_we_cant_read_but_arent_in_is_not_a_problem(self):
        self.write(".claude/settings.json", '// mine\n{"model": "opus"}\n')
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+off")
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {"agenda@hermes-agenda": [{"scope": "user"}]}})
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+wired\s+every turn \(as a plugin\)")
        self.fake("opencode")
        self.write(".config/opencode/opencode.json", '{ // mine\n "plugin": ["x"] }')
        self.assertRegex(self.agenda("doctor", "--agent", "opencode").stdout, r"opencode\s+off")
        self.write(".config/opencode/opencode.json", '{ // mine\n "plugin": ["github:zzzubair/hermes-agenda"] }')
        self.assertRegex(self.agenda("doctor", "--agent", "opencode").stdout, r"opencode\s+problem")

    def test_codex_plugin_and_setups_hook_go_together(self):
        self.write(".codex/config.toml", '[plugins."agenda@hermes-agenda"]\nenabled = true\n')
        self.agenda("setup", "--yes", "--agent", "codex")
        self.assertTrue(self.ours(self.read(".codex/hooks.json")))
        r = self.agenda("uninstall", "--yes", "--agent", "codex")
        self.assertRegex(r.stdout, r"codex\s+removed")
        self.assertFalse(self.ours(self.read(".codex/hooks.json")))
        self.assertEqual((self.home / ".codex/config.toml").read_text(), "")
        self.assertRegex(self.agenda("doctor", "--agent", "codex").stdout, r"codex\s+off")

    def test_a_bad_second_file_means_the_first_isnt_touched(self):
        self.write(".cursor/mcp.json", {"mcpServers": {}})
        self.write(".cursor/hooks.json", '{ // mine\n "version": 1 }')
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "cursor").returncode, 1)
        self.assertEqual(self.read(".cursor/mcp.json"), {"mcpServers": {}})

    def test_odd_shapes_fail_one_agent_cleanly_and_the_rest_go_on(self):
        self.write(".claude/settings.json", {"hooks": ["bad"]})
        self.write(".gemini/settings.json", {"hooks": {"BeforeAgent": {"not": "a list"}}})
        self.write(".codex/hooks.json", {"hooks": None})
        self.write(".claude/plugins/installed_plugins.json", {"plugins": [1]})
        for cmd in (("doctor",), ("setup", "--yes"), ("doctor",), ("uninstall", "--yes")):
            r = self.agenda(*cmd)
            self.assertNotIn("Traceback", r.stdout + r.stderr, cmd)
            self.assertNotIn("unexpected", r.stdout, cmd)
            if cmd[0] == "setup":
                self.assertRegex(r.stdout, r"claude\s+failed")
                self.assertRegex(r.stdout, r"gemini\s+failed")
                self.assertRegex(r.stdout, r"codex\s+done")  # null `hooks` is fixable, and the others' trouble didn't stop it
        self.assertEqual(self.read(".claude/settings.json"), {"hooks": ["bad"]})
        self.assertEqual(self.read(".gemini/settings.json"), {"hooks": {"BeforeAgent": {"not": "a list"}}})
        self.write(".claude/settings.json", {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": f"'{BIN} hook claude"}]}]}})
        self.assertNotIn("Traceback", self.agenda("doctor").stderr)  # an unclosed quote in our own command

    def test_agents_without_a_hook_read_as_off_until_wired(self):
        for d in (".codeium/windsurf", ".kiro/settings", ".config/amp"):
            (self.home / d).mkdir(parents=True)
        d = self.agenda("doctor", "--agent", "windsurf,kiro,amp")
        self.assertEqual(d.returncode, 0, d.stdout)
        self.assertEqual(d.stdout.count(" off"), 3)
        self.assertIn("nothing to remove", self.agenda("uninstall", "--yes", "--agent", "windsurf,kiro,amp").stdout)
        self.agenda("setup", "--yes", "--agent", "windsurf,kiro,amp")
        self.assertEqual(self.agenda("doctor", "--agent", "windsurf,kiro,amp").stdout.count(" wired"), 3)
        self.assertEqual(self.read(".config/amp/settings.json")["amp.mcpServers"]["agenda"]["args"], ["mcp"])

    def test_other_peoples_empty_events_and_own_prefixes_survive(self):
        self.write(".claude/settings.json", {"hooks": {"PreToolUse": [], "UserPromptSubmit": [self.HOOK]}})
        self.agenda("setup", "--yes", "--agent", "claude")
        data = self.read(".claude/settings.json")
        self.assertEqual(data["hooks"]["PreToolUse"], [])
        data["hooks"]["UserPromptSubmit"][1]["hooks"][0]["command"] = f"AGENDA_DIR=/x {BIN} hook claude"
        self.write(".claude/settings.json", data)
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+wired")
        self.agenda("setup", "--yes", "--agent", "claude")
        self.assertEqual(self.read(".claude/settings.json"), data)  # their env prefix is kept
        self.agenda("uninstall", "--yes", "--agent", "claude")
        self.assertEqual(self.read(".claude/settings.json"), {"hooks": {"PreToolUse": [], "UserPromptSubmit": [self.HOOK]}})

    def test_setup_again_rewrites_nothing(self):
        self.write(".cursor/mcp.json", {})
        self.agenda("setup", "--yes")
        files = [self.home / f for f in (".claude/settings.json", ".codex/hooks.json", ".cursor/mcp.json", ".cursor/hooks.json")]
        before = [(f.read_text(), f.stat().st_mtime_ns) for f in files]
        log = self.calls()
        self.agenda("setup", "--yes")
        self.assertEqual([(f.read_text(), f.stat().st_mtime_ns) for f in files], before)
        self.assertEqual(self.calls(), log)  # no `mcp remove` and `mcp add` again either
        self.assertNotIn("env", self.read(".cursor/mcp.json")["mcpServers"]["agenda"])  # Cursor's roots say where it works

    def test_claude_plugin_detection(self):
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {"agenda@hermes-agenda": [], "agenda@other": [{}]}})
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+off")  # an empty entry, someone else's plugin
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {"agenda@hermes-agenda": [{"scope": "local", "projectPath": "/p"}]}})
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+off")  # one project only
        self.agenda("setup", "--yes", "--agent", "claude")
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {"agenda@hermes-agenda": [{"scope": "user"}]}})
        self.assertIn("two copies", self.agenda("doctor", "--agent", "claude").stdout)
        data = self.read(".claude/settings.json")
        self.write(".claude/settings.json", {**data, "enabledPlugins": {"agenda@hermes-agenda": False}})
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+wired\s+every turn$")  # plugin switched off
        self.write(".claude/plugins/known_marketplaces.json", {"hermes-agenda": {"source": {"source": "github", "repo": "zzzubair/hermes-agenda"}}, "other": {}})
        r = self.agenda("uninstall", "--yes", "--agent", "claude")  # setup's copy, and the plugin manager's, on or off
        self.assertRegex(r.stdout, r"claude\s+removed")
        self.assertIn("claude plugin uninstall agenda@hermes-agenda -s user", self.calls())
        self.assertEqual(self.read(".claude/plugins/installed_plugins.json"), {"plugins": {}})
        self.assertEqual(self.read(".claude/plugins/known_marketplaces.json"), {"other": {}})
        self.assertEqual(self.read(".claude/settings.json").get("enabledPlugins"), {})
        self.assertFalse(self.ours(self.read(".claude/settings.json")))
        self.assertRegex(self.agenda("doctor", "--agent", "claude").stdout, r"claude\s+off")
        # installs for single projects go too, each from its own folder; one whose folder is gone is named
        proj, gone = self.home / "proj", str(self.home / "gone")
        proj.mkdir()
        market = {"hermes-agenda": {"source": {"source": "github", "repo": "zzzubair/hermes-agenda"}}}
        self.write(".claude/plugins/known_marketplaces.json", market)
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {"agenda@hermes-agenda": [
            {"scope": "local", "projectPath": str(proj)}, {"scope": "project", "projectPath": str(proj)},
            {"scope": "local", "projectPath": gone}]}})
        r = self.agenda("uninstall", "--yes", "--agent", "claude")
        self.assertRegex(r.stdout, r"claude\s+removed")
        self.assertIn(f"still listed for {gone}, which is gone", r.stdout)
        self.assertEqual(self.read(".claude/plugins/installed_plugins.json"),
                         {"plugins": {"agenda@hermes-agenda": [{"scope": "local", "projectPath": gone}]}})
        self.assertEqual(self.read(".claude/plugins/known_marketplaces.json"), market)  # removing it would take the gone one silently
        # someone else's plugin that uses the same name, or another plugin from that marketplace: both stay
        elses = self.home / "elses"
        elses.mkdir()
        for theirs in ({"plugins": {"agenda@hermes-agenda": [{"scope": "user", "installPath": str(elses)}]}},
                       {"plugins": {"calendar@hermes-agenda": [{"scope": "user"}]}}):
            self.write(".claude/plugins/installed_plugins.json", theirs)
            r = self.agenda("uninstall", "--yes", "--agent", "claude")
            self.assertIn("nothing to remove", r.stdout)
            self.assertIn("isn't this plugin, so it stays", r.stdout)
            self.assertNotIn("claude plugin marketplace remove", r.stdout)  # it would take theirs too
            self.assertEqual(self.read(".claude/plugins/installed_plugins.json"), theirs)
            self.assertEqual(self.read(".claude/plugins/known_marketplaces.json"), market)
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {
            "agenda@hermes-agenda": [{"scope": "local", "projectPath": gone}], "calendar@hermes-agenda": [{"scope": "user"}]}})
        r = self.agenda("uninstall", "--yes", "--agent", "claude")
        self.assertIn(f"still listed for {gone}, which is gone: harmless", r.stdout)
        self.assertNotIn("`claude plugin marketplace remove", r.stdout)
        # a marketplace of that name with nothing installed from it: only this plugin's goes
        self.write(".claude/plugins/installed_plugins.json", {"plugins": {}})
        cal = self.home / "calendar-market"
        cal.mkdir()
        for theirs in ({"hermes-agenda": {"source": {"source": "directory", "path": str(cal)}, "installLocation": str(cal)}},
                       {"hermes-agenda": {"source": {"source": "github", "repo": "someone/calendar"}}}):
            self.write(".claude/plugins/known_marketplaces.json", theirs)
            self.assertIn("nothing to remove", self.agenda("uninstall", "--yes", "--agent", "claude").stdout)
            self.assertEqual(self.read(".claude/plugins/known_marketplaces.json"), theirs)
        self.write(".claude/plugins/known_marketplaces.json", {"hermes-agenda": {"source": {"source": "directory", "path": str(ROOT)}}})
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "claude").stdout, r"claude\s+removed")
        self.assertEqual(self.read(".claude/plugins/known_marketplaces.json"), {})

    def test_codex_config_in_other_valid_toml_forms(self):
        self.write(".codex/config.toml", f"[mcp_servers.\"agenda\"] # mine\ncommand = '{BIN}'\nargs = ['mcp']\n")
        self.agenda("setup", "--yes", "--agent", "codex")
        self.assertNotIn("codex mcp", self.calls())  # already the right server
        self.assertRegex(self.agenda("doctor", "--agent", "codex").stdout, r"codex\s+wired")

    def test_codex_config_without_a_toml_parser(self):
        inst = self.inst()
        cases = {f'[mcp_servers.agenda]\ncommand = "{BIN}"\nargs = ["mcp"]\n': ("ok", False),
                 f"  [mcp_servers.\"agenda\"] # mine\n  command = '{BIN}'\n  args = ['mcp']\n": ("ok", False),
                 f'[mcp_servers.agenda]\ncommand = "{BIN}"\n': (inst.FOREIGN, False),
                 '[mcp_servers.other]\ncommand = "y"\n[plugins."agenda@hermes-agenda"]\nenabled = true\n': (None, True),
                 '[plugins."agenda@hermes-agenda"]\nenabled = false\n[plugins."agenda@other"]\nenabled = true\n': (None, False),
                 f'[mcp_servers]\nagenda = {{ command = "{BIN}", args = ["mcp"] }}\n': (inst.FOREIGN, False),  # can't read it: hands off
                 f'mcp_servers.agenda.command = "{BIN}"\n': (inst.FOREIGN, False),
                 # other spellings TOML allows for the same table: read, never mistaken for no server
                 '[mcp_servers . agenda]\ncommand = "/usr/bin/other"\nargs = []\n': (inst.FOREIGN, False),
                 f'["mcp_servers".agenda]\ncommand = "{BIN}"\nargs = ["mcp"]\n': ("ok", False),
                 f'[mcp_servers.agenda]\ncommand = "{BIN}"\nargs = ["mcp", 123]\n': (inst.FOREIGN, False),  # not just `mcp`
                 f'[mcp_servers.agenda]\ncommand = "{BIN}"\nargs = [\n  # "old"\n  "mcp",\n]\n': ("ok", False),
                 f'[mcp_servers.agenda]\ncommand = "{BIN}" # mine\nargs = ["mcp"] # too\n[mcp_servers.agenda.env]\nA = "b"\n': ("ok", False),
                 '[mcp_servers.agenda.env]\nA = "b"\n': (inst.FOREIGN, False),
                 '[mcp_servers.other]\ncommand = "y"\n[features]\nagenda = true\n': (None, False),  # another table's key
                 '[ plugins . "agenda@hermes-agenda" ]\nenabled = true # yes\n': (None, True)}
        cases.update({
            # TOML 1.1, which Codex reads and Python doesn't: an inline table over several lines
            'mcp_servers = {\n  agenda = { command = "/usr/bin/other", args = [] }\n}\n': (inst.FOREIGN, False),
            'mcp_servers = {\n  other = { command = "/usr/bin/other" }\n}\n': (None, False),
            f'[[mcp_servers.agenda]]\ncommand = "{BIN}"\nargs = ["mcp"]\n': (inst.FOREIGN, False),  # an array of tables isn't a server
            f'[mcp_servers.agenda] # see [docs]\ncommand = "{BIN}"\nargs = ["mcp"]\n[mcp_servers."my[tool]"]\ncommand = "x"\n': ("ok", False),
            '[mcp_servers]\n[projects."/work/[id]"]\nagenda = true\n': (None, False),
            # a line inside a longer array can pass for a table header: what follows it still counts
            'foo = [\n  ["x"]\n]\nmcp_servers.agenda.command = "/usr/bin/other"\n': (inst.FOREIGN, False),
            'foo = [\n  ["a", "b"]\n]\nmcp_servers = {\n  agenda = { command = "/usr/bin/other", args = [] }\n}\n': (inst.FOREIGN, False),
            '# was: [mcp_servers.agenda]\n[mcp_servers.other]\ncommand = "y"\n': (None, False),
            # the plugin switched on in the other ways TOML allows
            'plugins."agenda@hermes-agenda".enabled = true\n': (None, True),
            '[plugins]\n"agenda@hermes-agenda" = { enabled = true }\n': (None, True),
            'plugins = {\n  "agenda@hermes-agenda" = { enabled = true }\n}\n': (None, True),
            '[plugins]\n"agenda@hermes-agenda" = { enabled = false }\n"other@x" = { enabled = true }\n': (None, False),
            '[plugins]\n"agenda@hermes-agenda" = { "enabled" = true }\n': (None, True),
            '[plugins]\n"agenda@hermes-agenda" = {\n  enabled = true, # on\n}\n': (None, True),
            '[plugins]\n"agenda@hermes-agenda" = { enabled = false } # set enabled = true to turn it on\n': (None, False),
            '[plugins."agenda@hermes-agenda"]\n"enabled" = true\n': (None, True)})
        with mock.patch.dict(sys.modules, {"tomllib": None}), mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home / ".codex")}), \
                mock.patch.object(inst.shutil, "which", return_value=None):  # no Codex to ask: the reader is on its own
            for text, want in cases.items():  # as on Python 3.10, which has no tomllib
                self.write(".codex/config.toml", text)
                self.assertEqual((inst.Codex().server(), inst.Codex().plugin()), want, text)

    def test_codex_config_only_codex_can_read(self):
        # valid for Codex (TOML 1.1), not for Python's parser on any version: someone else's server
        theirs = 'mcp_servers = {\n  agenda = { command = "/usr/bin/other", args = [] }\n}\n'
        listed = lambda command, args, **env: json.dumps([{"name": "agenda", "transport": {"type": "stdio", "command": command, "args": args, "env": env or None}}])
        for codex_says in ({}, {"FAKE_CODEX_LIST": listed("/usr/bin/other", [])}):  # an older Codex, then one that can say
            self.write(".codex/config.toml", theirs)
            r = self.agenda("setup", "--yes", "--agent", "codex", **codex_says)
            self.assertEqual(r.returncode, 1, codex_says)
            self.assertIn("isn't this one", r.stdout)
            self.assertNotIn("mcp add", self.calls())
            self.assertFalse((self.home / ".codex/hooks.json").exists())
            self.assertEqual((self.home / ".codex/config.toml").read_text(), theirs)
        ours = {"FAKE_CODEX_LIST": listed(str(BIN), ["mcp"])}  # ours, in a form only Codex reads
        self.write(".codex/config.toml", 'mcp_servers = {\n  agenda = { command = "%s", args = ["mcp"] }\n}\n' % BIN)
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "codex", **ours).returncode, 0)
        self.assertNotIn("mcp add", self.calls())
        self.assertRegex(self.agenda("doctor", "--agent", "codex", **ours).stdout, r"codex\s+wired")
        # asked from inside a project, Codex would add that project's servers: setup is about the user's own
        self.write(".codex/config.toml", 'x = {\n  about = "agenda"\n}\n')
        project = {"FAKE_CODEX_LIST": "[]", "FAKE_CODEX_PROJECT_LIST": listed("/usr/bin/project-agenda", [])}
        self.assertRegex(self.agenda("doctor", "--agent", "codex", **project).stdout, r"codex\s+partial\s+\(server: missing\)")
        # the agenda plugin's server shows in Codex's list too: it is not a second copy in the config
        self.write(".codex/config.toml", 'x = {\n  agenda = 1\n}\n[plugins."agenda@hermes-agenda"]\nenabled = true\n')
        cache = self.home / ".codex/plugins/cache/hermes-agenda/agenda/1.2.0"
        plugin = {"FAKE_CODEX_LIST": listed(str(cache / "bin/agenda"), ["mcp"], PLUGIN_ROOT=str(cache))}
        self.assertRegex(self.agenda("doctor", "--agent", "codex", **plugin).stdout, r"codex\s+wired\s+every turn \(tool from the plugin\)")
        self.assertNotIn("in the way", self.agenda("doctor", "--agent", "codex", **plugin).stdout)
        # nor is it one when the config doesn't show the plugin (switched on in a way this reader misses)
        self.write(".codex/config.toml", 'x = {\n  agenda = 1\n}\n')
        for part in ("bin", "core"):
            shutil.copytree(ROOT / part, cache / part, ignore=shutil.ignore_patterns("__pycache__"))
        self.assertRegex(self.agenda("doctor", "--agent", "codex", **plugin).stdout, r"codex\s+partial\s+\(server: missing\)")
        # another plugin in Codex's folder that serves something called agenda is someone else's
        cal = self.home / ".codex/plugins/cache/other-market/calendar/1.0"
        cal.mkdir(parents=True)
        (cal / "server").write_text("#!/bin/sh\n")
        theirs = 'x = {\n  y = 1\n}\n[mcp_servers.agenda]\ncommand = "%s"\nargs = ["--calendar"]\n[mcp_servers.agenda.env]\nPLUGIN_ROOT = "%s"\n' % (cal / "server", cal)
        self.write(".codex/config.toml", theirs)
        calendar = {"FAKE_CODEX_LIST": listed(str(cal / "server"), ["--calendar"], PLUGIN_ROOT=str(cal))}
        r = self.agenda("setup", "--yes", "--agent", "codex", **calendar)
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't this one", r.stdout)
        self.assertEqual((self.home / ".codex/config.toml").read_text(), theirs)
        # someone else's server that happens to set PLUGIN_ROOT is not that plugin
        theirs = 'mcp_servers = {\n  agenda = { command = "/bin/echo", args = ["x"], env = { PLUGIN_ROOT = "/opt/other-calendar" } }\n}\n'
        self.write(".codex/config.toml", theirs)
        other = {"FAKE_CODEX_LIST": listed("/bin/echo", ["x"], PLUGIN_ROOT="/opt/other-calendar")}
        r = self.agenda("setup", "--yes", "--agent", "codex", **other)
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't this one", r.stdout)
        self.assertNotIn("mcp add", self.calls())
        self.assertEqual((self.home / ".codex/config.toml").read_text(), theirs)

    def test_agent_names(self):
        self.fake("agy")
        self.assertEqual(self.agenda("setup", "--dry-run", "--agent", "antigravity,agy").stdout.count("agy plugin install"), 1)
        r = self.agenda("setup", "--dry-run", "--agent", "claude", "--agent", "codex")
        self.assertIn("claude ", r.stdout)
        self.assertIn("codex ", r.stdout)
        for empty in (("--agent", ""), ("--agent=",), ("--agent", " , ")):
            for cmd in (("setup", "--yes"), ("doctor",), ("uninstall", "--yes")):
                self.assertEqual(self.agenda(*cmd, *empty).returncode, 2, (cmd, empty))


class SetupPluginManagers(SetupCase):
    def clone(self, name="agenda", at=None):
        """A copy of this repo under another folder name, as the README's ~/.local/share/agenda is."""
        dst = at or self.home / "share" / name
        for part in ("bin", "core", "adapters"):
            shutil.copytree(ROOT / part, dst / part, ignore=shutil.ignore_patterns("__pycache__"))
        return dst

    def test_opencode_from_a_clone_of_any_name(self):
        self.fake("opencode")
        dst = self.clone("my-todo")
        self.write(".config/opencode/opencode.json", {"theme": "x", "plugin": ["some-plugin", "/gone/elsewhere", "/other/plugins/agenda"]})
        for _ in range(2):
            self.assertEqual(self.agenda("setup", "--yes", "--agent", "opencode", bin=dst / "bin/agenda").returncode, 0)
        self.assertEqual(self.read(".config/opencode/opencode.json")["plugin"], ["some-plugin", "/gone/elsewhere", "/other/plugins/agenda", str(dst)])
        self.assertRegex(self.agenda("doctor", "--agent", "opencode", bin=dst / "bin/agenda").stdout, r"opencode\s+wired")
        moved = dst.rename(dst.parent / "my-todo-2")
        self.assertIn("which is gone", self.agenda("doctor", "--agent", "opencode", bin=moved / "bin/agenda").stdout)
        self.agenda("setup", "--yes", "--agent", "opencode", bin=moved / "bin/agenda")
        self.assertEqual(self.read(".config/opencode/opencode.json")["plugin"], ["some-plugin", "/gone/elsewhere", "/other/plugins/agenda", str(moved)])
        self.agenda("uninstall", "--yes", "--agent", "opencode", bin=moved / "bin/agenda")
        self.assertEqual(self.read(".config/opencode/opencode.json"), {"theme": "x", "plugin": ["some-plugin", "/gone/elsewhere", "/other/plugins/agenda"]})

    def test_opencode_new_key_and_existing_installs(self):
        self.fake("opencode")
        self.write(".config/opencode/opencode.json", {"plugins": [{"package": "x"}]})
        self.agenda("setup", "--yes", "--agent", "opencode")
        self.assertEqual(self.read(".config/opencode/opencode.json"), {"plugins": [{"package": "x"}, str(ROOT)]})
        for theirs in ({"plugin": ["github:zzzubair/hermes-agenda"]}, {"plugins": [{"package": "github:zzzubair/hermes-agenda#main"}]}):
            self.write(".config/opencode/opencode.json", theirs)
            self.assertIn("left as is", self.agenda("setup", "--yes", "--agent", "opencode").stdout)
            self.assertEqual(self.read(".config/opencode/opencode.json"), theirs)
            self.assertRegex(self.agenda("doctor", "--agent", "opencode").stdout, r"opencode\s+wired")
            self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "opencode").stdout, r"opencode\s+removed")
            self.assertEqual(self.read(".config/opencode/opencode.json"), {})

    def test_pi(self):
        self.fake("pi")
        self.cli("pi", "install", "/somewhere/else")
        self.agenda("setup", "--yes", "--agent", "pi")
        self.agenda("setup", "--yes", "--agent", "pi")
        self.assertEqual(self.calls().count(f"pi install {ROOT}"), 1)
        self.assertRegex(self.agenda("doctor", "--agent", "pi").stdout, r"pi\s+wired")
        self.assertEqual(self.agenda("uninstall", "--yes", "--agent", "pi").returncode, 0)
        left = self.cli("pi", "list")
        self.assertIn("somewhere/else", left)  # someone else's package, gone folder and all, isn't ours to clear
        self.assertNotIn(ROOT.name, left)
        self.cli("pi", "install", "git:github.com/zzzubair/hermes-agenda")  # the README's own install
        self.assertIn("left as is", self.agenda("setup", "--yes", "--agent", "pi").stdout)
        self.assertEqual(self.calls().count(f"pi install {ROOT}"), 1)
        self.assertRegex(self.agenda("doctor", "--agent", "pi").stdout, r"pi\s+wired\s+every turn \(as git:")
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "pi").stdout, r"pi\s+removed")
        self.assertNotIn("hermes-agenda", self.cli("pi", "list"))
        self.assertIn("somewhere/else", self.cli("pi", "list"))
        other = self.clone("my-todo")  # another clone of it, still there
        self.cli("pi", "install", str(other))
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "pi").stdout, r"pi\s+removed")
        self.assertNotIn("my-todo", self.cli("pi", "list"))

    def test_uninstall_leaves_packages_that_only_share_part_of_the_name(self):
        self.fake("opencode", "pi")
        theirs = ["github:someone/hermes-agenda-exporter", "@acme/hermes-agenda-bridge", "npm:hermes-agenda", "unrelated"]
        self.write(".config/opencode/opencode.json", {"plugins": theirs + ["github:someone/hermes-agenda#v1"]})  # a fork is agenda
        exporter = self.home / "hermes-agenda-exporter"
        exporter.mkdir()
        self.cli("pi", "install", str(exporter))
        self.cli("pi", "install", "git:github.com/someone/hermes-agenda-tools")
        self.cli("pi", "install", "https://github.com/zzzubair/hermes-agenda.git")
        r = self.agenda("uninstall", "--yes", "--agent", "opencode,pi")
        self.assertRegex(r.stdout, r"opencode\s+removed")
        self.assertRegex(r.stdout, r"pi\s+removed")
        self.assertEqual(self.read(".config/opencode/opencode.json")["plugins"], theirs)
        left = self.cli("pi", "list")
        self.assertIn("hermes-agenda-exporter", left)
        self.assertIn("hermes-agenda-tools", left)
        self.assertNotIn("zzzubair", left)
        self.assertRegex(self.agenda("doctor", "--agent", "opencode,pi").stdout, r"opencode\s+off\s*\n\s+pi\s+off")

    def test_pi_clone_that_moved(self):
        self.fake("pi")
        dst = self.clone("my-todo")
        self.agenda("setup", "--yes", "--agent", "pi", bin=dst / "bin/agenda")
        self.assertRegex(self.agenda("doctor", "--agent", "pi", bin=dst / "bin/agenda").stdout, r"pi\s+wired")
        moved = dst.rename(dst.parent / "my-todo-2")
        self.assertNotIn(str(dst), self.cli("pi", "list").replace("../../share/my-todo\n", ""))  # Pi no longer prints the folder
        self.assertIn("which is gone", self.agenda("doctor", "--agent", "pi", bin=moved / "bin/agenda").stdout)
        self.agenda("setup", "--yes", "--agent", "pi", bin=moved / "bin/agenda")
        self.assertEqual(self.cli("pi", "list").split(), ["User", "packages:", "../../share/my-todo-2", str(moved)])
        self.assertRegex(self.agenda("doctor", "--agent", "pi", bin=moved / "bin/agenda").stdout, r"pi\s+wired")
        self.agenda("uninstall", "--yes", "--agent", "pi", bin=moved / "bin/agenda")
        self.assertEqual(self.cli("pi", "list").strip(), "No packages installed.")

    def test_pi_installed_through_a_link(self):
        self.fake("pi")
        (self.home / "link").symlink_to(ROOT)
        self.cli("pi", "install", str(self.home / "link"))
        self.assertRegex(self.agenda("doctor", "--agent", "pi").stdout, r"pi\s+wired")
        self.assertEqual(self.agenda("uninstall", "--yes", "--agent", "pi").returncode, 0)
        self.assertEqual(self.cli("pi", "list").strip(), "No packages installed.")

    def test_pi_clone_inside_pis_own_folder(self):
        self.fake("pi")
        dst = self.clone(at=self.home / ".pi/agent/agenda")
        run = lambda *a: self.agenda(*a, "--agent", "pi", bin=dst / "bin/agenda")
        run("setup", "--yes")
        self.assertEqual(self.cli("pi", "list").split()[2], "agenda")  # kept as a bare name: no ./ says it's a folder
        self.assertRegex(run("doctor").stdout, r"pi\s+wired\s+every turn\s*$")
        self.assertEqual(run("uninstall", "--yes").returncode, 0)
        self.assertEqual(self.cli("pi", "list").strip(), "No packages installed.")

    def test_pi_listed_twice(self):
        self.fake("pi")
        (self.home / "link").symlink_to(ROOT)
        self.cli("pi", "install", str(self.home / "link"))
        self.cli("pi", "install", str(ROOT))
        self.assertIn("installed 2 times", self.agenda("doctor", "--agent", "pi").stdout)
        self.agenda("setup", "--yes", "--agent", "pi")
        self.assertRegex(self.agenda("doctor", "--agent", "pi").stdout, r"pi\s+wired")
        self.cli("pi", "install", str(self.home / "link"))
        self.assertEqual(len(self.read("pi.state.json")["pkgs"]), 2)  # by its folder and through the link again
        self.assertEqual(self.agenda("uninstall", "--yes", "--agent", "pi").returncode, 0)
        self.assertEqual(self.cli("pi", "list").strip(), "No packages installed.")  # every way it was listed

    def test_pi_same_folder_listed_twice(self):
        self.fake("pi")
        src = os.path.relpath(ROOT, self.home / ".pi/agent")
        twice = lambda: self.write("pi.state.json", {"pkgs": [src, src]})  # as a plain entry beside a filtered one
        twice()
        self.assertIn("installed 2 times", self.agenda("doctor", "--agent", "pi").stdout)
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "pi").returncode, 0)
        self.assertEqual(self.cli("pi", "list").split(), ["User", "packages:", src, str(ROOT)])  # `pi remove` took both: one is back
        self.assertRegex(self.agenda("doctor", "--agent", "pi").stdout, r"pi\s+wired")
        twice()
        self.assertEqual(self.agenda("uninstall", "--yes", "--agent", "pi").returncode, 0)
        self.assertEqual(self.cli("pi", "list").strip(), "No packages installed.")

    def test_pi_leftover_that_wont_go_is_reported(self):
        self.fake("pi")
        dst = self.clone("my-todo")
        self.agenda("setup", "--yes", "--agent", "pi", bin=dst / "bin/agenda")
        moved = dst.rename(dst.parent / "my-todo-2")
        self.cli("pi", "install", str(moved))  # this clone, beside the leftover of where it was
        self.assertIn("which is gone", self.agenda("doctor", "--agent", "pi", bin=moved / "bin/agenda").stdout)
        r = self.agenda("setup", "--yes", "--agent", "pi", bin=moved / "bin/agenda", FAKE_FAIL="pi remove")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stdout, r"pi\s+failed")

    def test_pi_list_as_the_real_one_prints_it(self):
        inst = self.inst()
        out = ("User packages:\n  agenda\n    /h/.pi/agent/agenda\n  ../../sym (filtered)\n    /h/sym\n  npm:@x/pkg\n"
               "    /h/.pi/agent/npm/x\n  ../../gone\n\nProject packages:\n  ./local\n    /proj/local\n")
        with mock.patch.object(inst, "_run", lambda *a, **k: (True, out)), mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": "/h/.pi/agent"}):
            self.assertEqual(inst.Pi().packages(), [("agenda", "/h/.pi/agent/agenda", True), ("../../sym", "/h/sym", True),
                                                    ("npm:@x/pkg", "/h/.pi/agent/npm/x", False), ("../../gone", "/h/gone", True)])

    def test_opencode_config_we_cant_parse_but_are_in(self):
        self.fake("opencode")
        text = '{ // mine\n "plugin": ["%s"] }' % ROOT
        self.write(".config/opencode/opencode.json", text)
        r = self.agenda("uninstall", "--yes", "--agent", "opencode")
        self.assertEqual(r.returncode, 1)  # not "nothing to remove": it's there and couldn't be taken out
        self.assertIn("isn't plain JSON", r.stdout)
        self.assertEqual((self.home / ".config/opencode/opencode.json").read_text(), text)

    def copilot(self, **env):
        lists = lambda: (self.cli("copilot", "plugin", "list"), self.cli("copilot", "plugin", "marketplace", "list"))
        self.agenda("setup", "--yes", "--agent", "copilot", **env)
        self.assertRegex(self.agenda("doctor", "--agent", "copilot", **env).stdout, r"copilot\s+wired")
        self.cli("copilot", "plugin", "uninstall", "agenda@hermes-agenda")  # a live plugin is only disabled by this
        self.assertRegex(self.agenda("doctor", "--agent", "copilot", **env).stdout, r"copilot\s+partial")
        self.agenda("setup", "--yes", "--agent", "copilot", **env)
        self.assertRegex(self.agenda("doctor", "--agent", "copilot", **env).stdout, r"copilot\s+wired")
        self.cli("copilot", "plugin", "uninstall", "agenda@hermes-agenda")
        self.assertEqual(self.agenda("uninstall", "--yes", "--agent", "copilot", **env).returncode, 0)  # disabled or not, it goes
        plugins, markets = lists()
        self.assertNotIn("agenda@hermes-agenda", plugins)
        self.assertNotIn("• hermes-agenda (", markets)
        # an install from GitHub: setup leaves it, on or off; uninstall takes it out
        self.cli("copilot", "plugin", "marketplace", "add", "zzzubair/hermes-agenda")
        before = self.calls()
        self.assertIn("left as is", self.agenda("setup", "--yes", "--agent", "copilot", **env).stdout)
        self.assertNotIn("plugin install", self.calls()[len(before):])  # registered but off: not ours to switch on
        self.cli("copilot", "plugin", "install", "agenda@hermes-agenda")
        self.assertIn("left as is", self.agenda("setup", "--yes", "--agent", "copilot", **env).stdout)
        self.assertRegex(self.agenda("doctor", "--agent", "copilot", **env).stdout, r"copilot\s+wired\s+.*another source")
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "copilot", **env).stdout, r"copilot\s+removed")
        self.assertNotIn("agenda@hermes-agenda", lists()[0])
        self.assertNotIn("GitHub: zzzubair/hermes-agenda", lists()[1])
        # a clone that moved away, whatever it was called
        self.cli("copilot", "plugin", "uninstall", "agenda@hermes-agenda")
        self.cli("copilot", "plugin", "marketplace", "remove", "hermes-agenda")
        self.cli("copilot", "plugin", "marketplace", "add", "/old/place/my-todo")
        self.cli("copilot", "plugin", "install", "agenda@hermes-agenda")
        self.assertIn("which is gone", self.agenda("doctor", "--agent", "copilot", **env).stdout)
        self.agenda("setup", "--yes", "--agent", "copilot", **env)
        self.assertIn(f"(Local: {ROOT})", lists()[1])
        self.assertRegex(self.agenda("doctor", "--agent", "copilot", **env).stdout, r"copilot\s+wired")
        self.cli("copilot", "plugin", "marketplace", "remove", "hermes-agenda")
        self.cli("copilot", "plugin", "marketplace", "add", "/old/place/my-todo")
        self.assertEqual(self.agenda("uninstall", "--yes", "--agent", "copilot", **env).returncode, 0)  # a moved clone's leftovers go too
        self.assertNotIn("• hermes-agenda (", lists()[1])
        self.assertIn("my-hermes-agenda", lists()[1])  # a marketplace whose name only ends like ours was never read as ours
        # the older direct install (`copilot plugin install <folder>`, no marketplace): setup leaves it, uninstall takes it
        self.cli("copilot", "plugin", "install", str(ROOT))
        before = self.calls()
        self.assertIn("left as is", self.agenda("setup", "--yes", "--agent", "copilot", **env).stdout)
        self.assertNotIn("marketplace add", self.calls()[len(before):])  # no second copy beside it
        self.assertRegex(self.agenda("doctor", "--agent", "copilot", **env).stdout, r"copilot\s+wired\s+.*without a marketplace")
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "copilot", **env).stdout, r"copilot\s+removed")
        self.assertNotIn("• agenda (v1.2.0)", lists()[0])
        self.cli("copilot", "plugin", "install", str(ROOT))
        self.cli("copilot", "plugin", "disable", "agenda")  # switched off, it goes too
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "copilot", **env).stdout, r"copilot\s+removed")
        self.assertNotIn("• agenda (v1.2.0)", lists()[0])

    def test_copilot(self):
        self.fake("copilot")
        self.copilot()

    def test_copilot_someone_elses_plugin_called_agenda(self):
        self.fake("copilot")
        (self.home / "elses" / "agenda").mkdir(parents=True)
        self.cli("copilot", "plugin", "install", str(self.home / "elses" / "agenda"))  # a direct install, and not this plugin
        self.assertRegex(self.agenda("doctor", "--agent", "copilot").stdout, r"copilot\s+off")
        self.agenda("setup", "--yes", "--agent", "copilot")
        self.assertRegex(self.agenda("doctor", "--agent", "copilot").stdout, r"copilot\s+wired\s+every turn, in trusted folders\s*$")
        self.agenda("uninstall", "--yes", "--agent", "copilot")
        self.assertNotIn("plugin uninstall agenda\n", self.calls())  # theirs stays
        self.assertIn("• agenda (", self.cli("copilot", "plugin", "list"))

    def test_copilot_marketplace_that_only_shares_the_name(self):
        self.fake("copilot")
        self.cli("copilot", "plugin", "marketplace", "add", "someone/calendar")  # named hermes-agenda, not this repo
        self.cli("copilot", "plugin", "install", "agenda@hermes-agenda")
        self.assertRegex(self.agenda("doctor", "--agent", "copilot").stdout, r"copilot\s+off\s+\(the hermes-agenda marketplace comes from someone/calendar")
        r = self.agenda("uninstall", "--yes", "--agent", "copilot")
        self.assertIn("nothing to remove", r.stdout)
        self.assertIn("left as is", r.stdout)
        self.assertIn("agenda@hermes-agenda", self.cli("copilot", "plugin", "list"))
        self.assertIn("GitHub: someone/calendar", self.cli("copilot", "plugin", "marketplace", "list"))
        self.cli("copilot", "plugin", "install", str(ROOT))  # ours, directly, beside theirs: one copy of agenda
        self.assertRegex(self.agenda("doctor", "--agent", "copilot").stdout, r"copilot\s+wired\s+.*without a marketplace")
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "copilot").stdout, r"copilot\s+removed")
        self.assertIn("agenda@hermes-agenda", self.cli("copilot", "plugin", "list"))
        # from a repo that is this plugin's, but Copilot's copy of it holds something else
        self.cli("copilot", "plugin", "marketplace", "remove", "hermes-agenda", "--force")
        self.cli("copilot", "plugin", "marketplace", "add", "zzzubair/hermes-agenda")
        self.cli("copilot", "plugin", "install", "agenda@hermes-agenda")
        (self.home / ".copilot/installed-plugins/hermes-agenda/agenda").mkdir(parents=True)
        self.assertIn("nothing to remove", self.agenda("uninstall", "--yes", "--agent", "copilot").stdout)
        (self.home / ".copilot/installed-plugins/hermes-agenda/agenda/core").mkdir()
        (self.home / ".copilot/installed-plugins/hermes-agenda/agenda/core/agenda.py").write_text("")
        self.assertRegex(self.agenda("uninstall", "--yes", "--agent", "copilot").stdout, r"copilot\s+removed")
        self.assertNotIn("• hermes-agenda (", self.cli("copilot", "plugin", "marketplace", "list"))

    def test_copilot_without_json_output(self):
        self.fake("copilot")
        self.copilot(FAKE_COPILOT_OLD="1")

    def test_antigravity_someone_elses_plugin_called_agenda(self):
        self.fake("agy")
        (self.home / "elses" / "agenda").mkdir(parents=True)
        self.cli("agy", "plugin", "install", str(self.home / "elses" / "agenda"))
        self.assertRegex(self.agenda("doctor", "--agent", "agy").stdout, r"antigravity\s+off\s+\(another plugin")
        before = self.calls()
        r = self.agenda("setup", "--yes", "--agent", "agy")
        self.assertEqual(r.returncode, 1)  # `agy plugin install` would replace theirs without a word
        self.assertIn("isn't this one", r.stdout)
        self.assertIn("nothing to remove", self.agenda("uninstall", "--yes", "--agent", "agy").stdout)
        self.assertNotIn("agy plugin install", self.calls()[len(before):])
        self.assertNotIn("agy plugin uninstall", self.calls())
        self.assertIn("agenda (enabled", self.cli("agy", "plugin", "list"))

    def test_antigravity(self):
        self.fake("agy")
        for env in ({}, {"FAKE_AGY_OLD": "1"}, {"FAKE_AGY_DIR": str(self.home / "profile/plugins")}):  # as now; no --json; kept elsewhere
            run = lambda *a: self.agenda(*a, "--agent", "agy", **env)
            self.assertRegex(run("doctor").stdout, r"antigravity\s+off", env)
            run("setup", "--yes")
            self.assertRegex(run("doctor").stdout, r"antigravity\s+wired", env)
            self.assertEqual(run("setup", "--yes").returncode, 0, env)
            run("uninstall", "--yes")
            self.assertRegex(run("doctor").stdout, r"antigravity\s+off", env)

    def test_antigravity_plugins_kept_somewhere_else(self):
        self.fake("agy")
        env = {"FAKE_AGY_DIR": str(self.home / "profile/plugins")}  # Antigravity says where; nothing is assumed
        (self.home / "elses" / "agenda").mkdir(parents=True)
        subprocess.run([str(self.home / "bin/agy"), "plugin", "install", str(self.home / "elses" / "agenda")], env={**self.env, **env}, check=True)
        self.assertRegex(self.agenda("doctor", "--agent", "agy", **env).stdout, r"antigravity\s+off\s+\(another plugin")
        self.assertEqual(self.agenda("setup", "--yes", "--agent", "agy", **env).returncode, 1)
        self.assertIn("nothing to remove", self.agenda("uninstall", "--yes", "--agent", "agy", **env).stdout)
        self.assertEqual(self.calls().count("agy plugin install"), 1)  # theirs, and no other
        self.assertNotIn("agy plugin uninstall", self.calls())


class Manifests(unittest.TestCase):
    def test_hook_commands_quote_the_plugin_root(self):
        claude = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
        copilot = json.loads((ROOT / "com.github.copilot" / "hooks" / "hooks.json").read_text())
        for cmd in (claude["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"],
                    copilot["hooks"]["userPromptSubmitted"][0]["command"]):
            self.assertTrue(cmd.startswith('"${'), cmd)

    def test_versions_match(self):
        versions = {json.loads((ROOT / p).read_text())["version"]
                    for p in ("plugin.json", "package.json", ".claude-plugin/plugin.json", ".cursor-plugin/plugin.json")}
        versions.add(next(l.split(":", 1)[1].strip().strip('"') for l in (ROOT / "plugin.yaml").read_text().splitlines() if l.startswith("version:")))
        self.assertEqual(len(versions), 1, versions)


class InstallAndUpdate(SetupCase):
    """install.sh and `agenda update`, against a git repo made from this checkout."""
    GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}

    def setUp(self):
        super().setUp()
        self.src = self.home / "src"
        shutil.copytree(ROOT, self.src, ignore=shutil.ignore_patterns(".git", "__pycache__", "tests"))
        self.git("init", "-q", "-b", "main")
        self.commit("first")
        self.dest = self.home / ".local/share/agenda"

    def git(self, *args, cwd=None):
        r = subprocess.run(["git", *args], cwd=cwd or self.src, capture_output=True, text=True, env={**self.env, **self.GIT})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def commit(self, subject, cwd=None, file="NOTES"):
        with open((cwd or self.src) / file, "a") as f:
            f.write(subject + "\n")
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", subject, cwd=cwd)

    def install(self, *args, **env):
        # a session of its own: no terminal to ask on, wherever the tests run
        return subprocess.run(["sh", str(ROOT / "install.sh"), *args], capture_output=True, text=True, cwd=self.home,
                              env={**self.env, "AGENDA_REPO": str(self.src), **env}, timeout=120,
                              stdin=subprocess.DEVNULL, start_new_session=True)

    def test_install_clones_links_and_runs_setup(self):
        r = self.install("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"cloning {self.src} into {self.dest}", r.stdout)
        self.assertTrue((self.dest / "core/agenda.py").is_file())
        link = self.home / ".local/bin/agenda"
        self.assertEqual(os.readlink(link), str(self.dest / "bin/agenda"))
        self.assertIn("isn't on your PATH", r.stdout)
        self.assertRegex(r.stdout, r"claude\s+add a UserPromptSubmit hook")
        self.assertFalse((self.home / ".claude/settings.json").exists())  # only shown
        r = self.install()  # nobody to ask
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("updating the clone", r.stdout)
        self.assertIn("not a terminal: run again with --yes", r.stdout)
        self.assertFalse((self.home / ".claude/settings.json").exists())
        self.commit("second")
        r = self.install("--yes", "--agent", "claude", PATH=f"{link.parent}:{self.env['PATH']}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("PATH", r.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.ours(self.read(".claude/settings.json"))[0]["command"], f"{self.dest}/bin/agenda hook claude")
        d = self.agenda("doctor", "--agent", "claude", bin=link)
        self.assertRegex(d.stdout, r"claude\s+wired")
        self.assertIn("`agenda update` updates it", r.stdout)

    def test_install_leaves_what_isnt_its_own(self):
        other = self.home / "notes"
        other.mkdir()
        (other / "todo.txt").write_text("mine")
        r = self.install("--yes", AGENDA_HOME=str(other))
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't a clone of agenda", r.stderr)
        self.assertEqual(os.listdir(other), ["todo.txt"])
        self.assertFalse((self.home / ".local/bin").exists())
        self.assertNotIn("agenda setup", r.stdout)
        empty = self.home / "empty"
        empty.mkdir()
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/agenda").write_text("#!/bin/sh\n")  # another program of that name
        r = self.install("--dry-run", AGENDA_HOME=str(empty))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((empty / "core/agenda.py").is_file())
        self.assertIn("is already there and isn't this clone; left as is", r.stdout)
        self.assertEqual((self.home / ".local/bin/agenda").read_text(), "#!/bin/sh\n")
        self.assertIn("agenda setup", r.stdout)
        self.write("bin/python3", '#!/bin/sh\n[ "$1" = -V ] && echo "Python 3.8.10"\nexit 1\n')
        (self.home / "bin/python3").chmod(0o755)
        r = self.install("--dry-run")
        self.assertEqual(r.returncode, 1)
        self.assertIn("needs Python 3.10 or later; python3 here is Python 3.8.10", r.stderr)
        self.assertFalse(self.dest.exists())

    def test_update_pulls_and_refreshes(self):
        self.fake("agy")
        self.git("clone", "-q", str(self.src), str(self.dest), cwd=self.home)
        bin = self.dest / "bin/agenda"
        r = self.agenda("update", bin=bin)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("no agents here have agenda from setup", r.stdout)
        self.agenda("setup", "--yes", "--agent", "claude,antigravity", bin=bin)
        log = self.calls()
        r = self.agenda("update", bin=bin)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("already up to date", r.stdout)
        self.assertIn("antigravity  copy refreshed", r.stdout)
        self.assertRegex(r.stdout, r"claude\s+wired")  # checked by doctor, not rewired
        self.assertRegex(r.stdout, r"antigravity\s+wired")
        self.assertNotIn("agenda setup:", r.stdout)
        self.assertEqual([c for c in self.calls()[len(log):].splitlines() if " list" not in c],
                         [f"agy plugin install {self.dest}"])  # only its copy is refreshed
        self.assertNotIn("restart", r.stdout)
        self.commit("Fix the thing")
        self.commit("Add another thing")
        r = self.agenda("update", bin=bin)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("2 new commits:", r.stdout)
        self.assertRegex(r.stdout, r"[0-9a-f]+ Add another thing\n\s+[0-9a-f]+ Fix the thing")
        self.assertIn("restart running agents", r.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.agenda("doctor", "--agent", "claude,antigravity", bin=bin).stdout.count(" wired"), 2)
        # a local commit of theirs and a new one upstream: git won't fast-forward, and nothing is touched
        self.commit("mine", cwd=self.dest, file="LOCAL")
        self.commit("upstream")
        head, log = self.git("rev-parse", "HEAD", cwd=self.dest), self.calls()
        r = self.agenda("update", bin=bin)
        self.assertEqual(r.returncode, 1)
        self.assertIn("git pull failed, so nothing was changed", r.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), head)
        self.assertEqual([c for c in self.calls()[len(log):].splitlines() if " list" not in c], [])  # only asked, changed nothing
        self.assertNotIn("agenda setup", r.stdout)

    def test_update_changes_no_config(self):
        self.git("clone", "-q", str(self.src), str(self.dest), cwd=self.home)
        bin = self.dest / "bin/agenda"
        self.agenda("setup", "--yes", "--agent", "codex", bin=bin)
        config = self.home / ".codex/config.toml"
        config.write_text(config.read_text() + "enabled = false\n")  # switched off on purpose
        self.write(".gemini/settings.json", {"mcpServers": {"agenda": {"command": str(bin), "args": ["mcp"]}}})  # tool only, by hand
        self.agenda("update", bin=bin)  # the new code is about to be pulled
        before = {f: (self.home / f).read_text() for f in (".codex/config.toml", ".codex/hooks.json", ".gemini/settings.json")}
        log = self.calls()
        self.commit("upstream")
        r = self.agenda("update", bin=bin)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertRegex(r.stdout, r"codex\s+partial\s+\(the `agenda` server is switched off")
        self.assertRegex(r.stdout, r"gemini\s+partial")
        self.assertIn("`agenda setup` repairs what doctor reports (it shows what it will change and asks first)", r.stdout)
        self.assertEqual({f: (self.home / f).read_text() for f in before}, before)
        self.assertEqual([c for c in self.calls()[len(log):].splitlines() if " list" not in c], [])

    def test_update_never_stashes_local_edits(self):
        self.git("clone", "-q", str(self.src), str(self.dest), cwd=self.home)
        self.git("config", "merge.autostash", "true", cwd=self.dest)
        (self.dest / "NOTES").write_text("my own edit\n")
        self.commit("upstream edit of the same file")
        head = self.git("rev-parse", "HEAD", cwd=self.dest)
        r = self.agenda("update", bin=self.dest / "bin/agenda")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("git pull failed, so nothing was changed", r.stdout)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.dest), head)
        self.assertEqual((self.dest / "NOTES").read_text(), "my own edit\n")
        self.assertEqual(self.git("stash", "list", cwd=self.dest), "")
        self.assertEqual(self.git("status", "--porcelain", cwd=self.dest), "M NOTES")

    def test_install_to_a_relative_folder(self):
        r = self.install("--dry-run", AGENDA_HOME="my agenda")
        self.assertEqual(r.returncode, 0, r.stderr)
        link = self.home / ".local/bin/agenda"
        self.assertEqual(os.readlink(link), f"{self.home}/my agenda/bin/agenda")
        self.assertTrue(link.resolve().is_file())
        self.assertIn(f"agenda is in {self.home}/my agenda.", r.stdout)

    def test_update_only_pulls_a_clone_of_its_own(self):
        plain = self.clone("plain")  # a copy, not a git clone
        r = self.agenda("update", bin=plain / "bin/agenda")
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't a git clone", r.stdout)
        inside = self.home / "dotfiles"
        shutil.copytree(self.src, inside / "agenda", ignore=shutil.ignore_patterns(".git"))
        self.git("init", "-q", cwd=inside)  # a folder inside someone else's repo
        r = self.agenda("update", bin=inside / "agenda/bin/agenda")
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't a git clone", r.stdout)
        self.git("clone", "-q", str(self.src), str(self.home / ".cache/x/agenda"), cwd=self.home)
        r = self.agenda("update", bin=self.home / ".cache/x/agenda/bin/agenda")
        self.assertEqual(r.returncode, 1)
        self.assertIn("update it where it came from", r.stdout)
        self.assertEqual(self.agenda("update", "now", bin=BIN).returncode, 1)
        self.assertEqual(self.calls(), "")


if __name__ == "__main__":
    unittest.main()
