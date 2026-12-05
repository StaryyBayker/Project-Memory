"""Project Memory tests: isolated files, no bot imports, network or runtime data."""
import copy
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools.project_memory import Memory, MemoryError, ROOT, atomic_write, encoded, read_json


class ProjectMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="project-memory-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.memory = Memory(self.root)
        (self.root / "src").mkdir()
        (self.root / "src/example.py").write_text("value = 1\n", encoding="utf-8")

    def record(self, key="test", title="Username identity regression", date="2026-10-14"):
        return self.memory.template(title, key, date)

    def add(self, key="test", **kwargs):
        return self.memory.save(self.record(key, **kwargs), 0)

    def evidence(self, record):
        record["evidence"] = [{"id": "E1", "path": "src/example.py", "sha256": None, "kind": "code", "note": "synthetic"}]
        record["root_cause"] = {"text": "Synthetic cause", "state": "confirmed", "confidence": "high", "evidence": ["E1"]}
        return record

    def test_create_checkpoint_restart_and_export_shape(self):
        first = self.add()
        record = copy.deepcopy(first)
        record["status"] = "active"
        record["checkpoint"]["next_steps"] = ["python -m unittest tests.test_project_memory"]
        second = self.memory.save(record, 1)
        fresh = Memory(self.root)
        self.assertEqual(fresh.latest(first["task_id"]), second)
        self.assertEqual(fresh.context()["open_total"], 1)
        self.assertEqual(read_json(fresh.revisions(first["task_id"])[0]), first)
        self.assertFalse(fresh.validate()["errors"])

    def test_expected_revision_prevents_lost_updates(self):
        first = self.add()
        self.memory.save(first, 1)
        with self.assertRaisesRegex(MemoryError, "Revision conflict"):
            self.memory.save(first, 1)
        self.assertEqual(len(self.memory.revisions(first["task_id"])), 2)

    def test_duplicate_origin_key_and_title_are_distinct(self):
        self.add()
        with self.assertRaisesRegex(MemoryError, "Duplicate origin_key"):
            self.add()
        self.add("another")
        self.assertEqual(len(self.memory.all()), 2)

    def test_immutable_origin_key_and_created_at(self):
        record = self.add()
        for key in ("origin_key", "created_at"):
            edited = copy.deepcopy(record)
            edited[key] += "x"
            with self.assertRaises(MemoryError):
                self.memory.save(edited, 1)

    def test_confirmed_claim_requires_evidence_and_hash_detects_change(self):
        bad = self.record()
        bad["root_cause"]["state"] = "confirmed"
        with self.assertRaises(MemoryError):
            self.memory.save(bad, 0)
        good = self.memory.save(self.evidence(self.record()), 0)
        self.assertFalse(self.memory.freshness(good)["evidence"])
        (self.root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
        self.assertEqual(self.memory.freshness(good)["evidence"][0]["state"], "changed")
        report = self.memory.validate()
        self.assertFalse(report["warnings"])
        self.assertTrue(report["preserved"])

    def test_missing_evidence_and_unsafe_paths(self):
        for path in (".env", "runtime_data/x.json", "backups/x", "../escape", "C:/absolute", "src\\example.py", "missing.txt"):
            record = self.evidence(self.record())
            record["evidence"][0]["path"] = path
            with self.subTest(path=path), self.assertRaises(MemoryError):
                self.memory.save(record, 0)

    def test_secret_and_personal_reference_rejected(self):
        for value in ("123456789:" + "a" * 30, "https://t.me/private_person", "@private_person", "tg://user?id=12345"):
            record = self.record()
            record["summary"] = value
            with self.subTest(value=value[:10]), self.assertRaisesRegex(MemoryError, "secret or personal"):
                self.memory.save(record, 0)

    def test_unknown_schema_fields_types_and_invalid_claims(self):
        for field, value in (("schema_version", 2), ("extra", True), ("status", "maybe"), ("checks", {}), ("files", "file"), ("related", [None])):
            record = self.record()
            record[field] = value
            with self.subTest(field=field), self.assertRaises((MemoryError, TypeError, ValueError)):
                self.memory.save(record, 0)

    def test_completed_requires_explicit_check_but_not_fabricated_pass(self):
        record = self.evidence(self.record())
        record["status"] = "completed"
        record["solution"] = "Resolved in historical report"
        with self.assertRaises(MemoryError):
            self.memory.save(record, 0)
        record["checks"] = [{"command": "historical check", "result": "historical", "environment": "reported only", "evidence": ["E1"]}]
        self.memory.save(record, 0)

    def test_broken_hash_chain_and_gap_are_rejected(self):
        first = self.add()
        self.memory.save(first, 1)
        initial = self.memory.revisions(first["task_id"])[0]
        data = read_json(initial)
        data["summary"] = "tampered"
        initial.write_bytes(encoded(data))
        self.assertTrue(self.memory.validate()["errors"])
        with self.assertRaises(MemoryError):
            self.memory.latest(first["task_id"])
        initial.unlink()
        self.assertTrue(self.memory.validate()["errors"])

    def test_duplicate_json_keys_rejected(self):
        p = self.root / "duplicate.json"
        p.write_text('{"a":1,"a":2}')
        with self.assertRaises(MemoryError):
            read_json(p)

    def test_failed_atomic_publish_preserves_previous_revision(self):
        first = self.add()
        with mock.patch("tools.project_memory.os.replace", side_effect=OSError("injected")):
            with self.assertRaises(OSError):
                self.memory.save(first, 1)
        self.assertEqual(self.memory.latest(first["task_id"]), first)
        self.assertFalse(list(self.memory.tasks.rglob(".pending-*")))

    def test_process_crash_before_publish_and_lock_recovery(self):
        first = self.add()
        script = """
import os, sys
from pathlib import Path
from tools.project_memory import Memory
import tools.project_memory as pm
m=Memory(Path(sys.argv[1]))
r=m.latest(sys.argv[2])
pm.os.replace=lambda *args: os._exit(23)
m.save(r,1)
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.root), first["task_id"]], cwd=ROOT, capture_output=True)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(self.memory.latest(first["task_id"]), first)
        self.assertTrue(any("Unpublished" in w for w in self.memory.validate()["warnings"]))
        self.assertEqual(self.memory.save(first, 1)["revision"], 2)

    def test_two_writers_never_overwrite_same_revision(self):
        first = self.add()
        script = """
import sys,time
from pathlib import Path
from tools.project_memory import Memory, MemoryError
m=Memory(Path(sys.argv[1])); r=m.latest(sys.argv[2])
time.sleep(0.15)
try: m.save(r,1)
except MemoryError: sys.exit(2)
"""
        processes = [subprocess.Popen([sys.executable, "-c", script, str(self.root), first["task_id"]], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        results = []
        for p in processes:
            _, error = p.communicate(timeout=15)
            results.append(p.returncode)
            self.assertFalse(error, error)
        self.assertEqual(sorted(results), [0, 2])
        self.assertEqual(self.memory.latest(first["task_id"])["revision"], 2)

    def test_unicode_search_expands_identity_terms_and_bounds_results(self):
        for i in range(8):
            record = self.record(str(i), title="Сохранение публичной сущности")
            record["tags"] = ["identity", "sender_chat"]
            self.memory.save(record, 0)
        result = self.memory.search("юзернеймы", 3)
        self.assertEqual(len(result), 3)
        self.assertTrue(all(r["kind"] == "task" for r in result))
        self.assertEqual(self.memory.search('" OR * ;'), [])

    def test_search_rebuilds_when_record_changes(self):
        record = self.add(title="alphaunique")
        self.assertTrue(self.memory.search("alphaunique"))
        record["title"] = "betaunique"
        record["summary"] = "betaunique"
        record["problem"] = "betaunique"
        self.memory.save(record, 1)
        self.assertTrue(self.memory.search("betaunique"))
        self.assertFalse(self.memory.search("alphaunique"))

    def test_corrupt_disposable_index_rebuild_does_not_touch_history(self):
        record = self.add()
        self.memory.reindex()
        cache = self.memory.cache / "search.sqlite3"
        cache.write_bytes(b"broken database")
        self.assertTrue(self.memory.search("username"))
        self.assertEqual(cache.read_bytes(), b"broken database")
        self.memory.reindex()
        self.assertNotEqual(cache.read_bytes(), b"broken database")
        self.assertTrue(self.memory.search("username"))
        self.assertEqual(self.memory.latest(record["task_id"]), record)

    def test_parallel_context_reads_while_writer_lock_is_held(self):
        record = self.add()
        self.memory.reindex()
        with self.memory.lock(), ThreadPoolExecutor(max_workers=4) as readers:
            results = list(readers.map(lambda _: self.memory.context("username"), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(results[0]["matches"][0]["id"], record["task_id"])

    def test_context_uses_memory_index_when_writes_are_denied(self):
        record = self.add()
        self.memory.reindex()
        cache = self.memory.cache / "search.sqlite3"
        old_index = cache.read_bytes()
        record["title"] = "ReadOnlyNeedle"
        saved = self.memory.save(record, 1)
        connect = sqlite3.connect

        def read_only_connect(database, *args, **kwargs):
            self.assertTrue(database == ":memory:" or database.endswith("?mode=ro"))
            return connect(database, *args, **kwargs)

        with mock.patch.object(self.memory, "lock", side_effect=PermissionError("read only")), \
                mock.patch("tools.project_memory.sqlite3.connect", side_effect=read_only_connect):
            result = self.memory.context("ReadOnlyNeedle")
            with self.assertRaises(PermissionError):
                self.memory.save(saved, 2)
        self.assertEqual(result["matches"][0]["path"], self.memory.ref(saved))
        self.assertEqual(cache.read_bytes(), old_index)
        self.assertEqual(len(self.memory.revisions(saved["task_id"])), 2)

    def test_related_does_not_claim_same_cause(self):
        a = self.record("a"); a["tags"] = ["identity"]
        a = self.memory.save(a, 0)
        b = self.record("b"); b["tags"] = ["identity"]
        b["related"] = [{"task_id": a["task_id"], "type": "related_to", "reason": "Shared concept, distinct unconfirmed causes"}]
        b = self.memory.save(b, 0)
        result = self.memory.related(b["task_id"])
        self.assertEqual(result["candidates"][0]["id"], a["task_id"])
        self.assertIn("not the same root cause", result["warning"])
        self.assertFalse(self.memory.validate()["errors"])

    def test_dangling_relation_rejected(self):
        record = self.record()
        record["related"] = [{"task_id": "PM-20261001-000000000000", "type": "related_to", "reason": "missing"}]
        with self.assertRaises(MemoryError):
            self.memory.save(record, 0)

    def test_month_year_sources_keep_details_and_detect_staleness(self):
        first = self.add()
        source_bytes = self.memory.revisions(first["task_id"])[0].read_bytes()
        self.memory.summary("2026-10")
        self.memory.summary("2026")
        self.assertFalse(any(r["stale"] for r in self.memory.summary_status()))
        self.memory.save(first, 1)
        self.assertTrue(all(r["stale"] for r in self.memory.summary_status()))
        self.assertEqual(self.memory.revisions(first["task_id"])[0].read_bytes(), source_bytes)
        self.memory.summary("2026-10")
        self.memory.summary("2026")
        md = (self.memory.home / "summaries/2026-10.md").read_text(encoding="utf-8")
        self.assertIn("000002.json", md)
        self.assertFalse(any(r["stale"] for r in self.memory.summary_status()))

    def test_inventory_preserves_sources_and_classifies_old_plan(self):
        docs = self.root / "docs"
        docs.mkdir()
        old = docs / "SQLITE_MIGRATION_PLAN.md"
        old.write_text("# Previous plan\nprivate body is not indexed\n", encoding="utf-8")
        before = old.read_bytes()
        inventory = self.memory.inventory()
        self.assertEqual(inventory[0]["category"], "historical-plan")
        self.assertEqual(old.read_bytes(), before)
        self.assertFalse(self.memory.search("private"))
        self.assertTrue(self.memory.search("Previous"))

    def test_cli_fresh_process_and_invalid_save_exit_codes(self):
        cli = ROOT / "tools/project_memory.py"
        cmd = [sys.executable, str(cli), "--root", str(self.root)]
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        result = subprocess.run([*cmd, "new", "--title", "Username", "--key", "cli"], capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        task = json.loads(result.stdout)
        result = subprocess.run([*cmd, "context", "юзернейм"], capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["open"][0]["task_id"], task["task_id"])
        result = subprocess.run([*cmd, "new", "--title", "Duplicate", "--key", "cli"], capture_output=True, env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("error", json.loads(result.stderr))
        self.memory.local(self.memory.ref(task)).write_text("{", encoding="utf-8")
        result = subprocess.run([*cmd, "validate"], capture_output=True, env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(json.loads(result.stdout)["errors"])

    def test_published_schema_matches_record_and_future_extension_is_preserved(self):
        schema = read_json(ROOT / "docs/project-memory/task.schema.json")
        draft = self.record()
        self.assertEqual(set(schema["required"]), set(draft))
        draft["extensions"] = {"future_tool.v1": {"assessment": "unknown"}}
        record = self.memory.save(draft, 0)
        self.assertEqual(self.memory.latest(record["task_id"])["extensions"], draft["extensions"])

    def test_missing_summary_manifest_and_new_month_stale_year(self):
        self.add()
        self.memory.summary("2026-10")
        self.memory.summary("2026")
        (self.memory.home / "summaries/2026-10.sources.json").unlink()
        state = {r["period"]: r["stale"] for r in self.memory.summary_status()}
        self.assertTrue(state["2026-10"])
        self.memory.summary("2026-09")
        state = {r["period"]: r["stale"] for r in self.memory.summary_status()}
        self.assertTrue(state["2026"])

    def test_historical_personal_subheading_not_copied_to_inventory(self):
        folder = self.root / "docs/audits"
        folder.mkdir(parents=True)
        (folder / "old.md").write_text("# Technical report\n## Real Person Name\n", encoding="utf-8")
        entry = self.memory.inventory()[0]
        self.assertEqual(entry["headings"], ["Technical report"])
        self.assertFalse(self.memory.search("Person"))

    def test_explicit_supersession_is_visible_in_search(self):
        old = self.add("old", title="uniqueobsolete")
        new = self.record("new", title="replacement")
        new["related"] = [{"task_id": old["task_id"], "type": "supersedes", "reason": "Updated contract"}]
        new = self.memory.save(new, 0)
        result = self.memory.search("uniqueobsolete")
        self.assertEqual(result[0]["superseded_by"], [new["task_id"]])

    def test_plural_russian_query_finds_identity_concept(self):
        draft = self.record(title="Public entity")
        draft["tags"] = ["sender_chat"]
        task = self.memory.save(draft, 0)
        self.assertEqual(self.memory.search("ошибка юзернеймов")[0]["id"], task["task_id"])

    def test_nonfinite_json_rejected(self):
        path = self.root / "nan.json"
        path.write_text('{"metric":NaN}')
        with self.assertRaises(MemoryError):
            read_json(path)

    def test_cli_outputs_utf8_even_with_legacy_python_encoding(self):
        env = {**os.environ, "PYTHONIOENCODING": "cp1251"}
        result = subprocess.run([sys.executable, str(ROOT / "tools/project_memory.py"), "--root", str(self.root), "new", "--title", "Ошибка юзернеймов", "--key", "utf8"], capture_output=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.decode("utf-8"))["title"], "Ошибка юзернеймов")


    def test_crash_after_publish_is_visible_and_old_retry_conflicts(self):
        first = self.add()
        script = """
import os,sys
from pathlib import Path
from tools.project_memory import Memory
import tools.project_memory as pm
m=Memory(Path(sys.argv[1])); r=m.latest(sys.argv[2])
replace=pm.os.replace
def crash_after(source,target):
    replace(source,target)
    os._exit(24)
pm.os.replace=crash_after
m.save(r,1)
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.root), first["task_id"]], cwd=ROOT, capture_output=True)
        self.assertEqual(result.returncode, 24, result.stderr)
        self.assertEqual(self.memory.latest(first["task_id"])["revision"], 2)
        with self.assertRaises(MemoryError):
            self.memory.save(first, 1)
        self.assertFalse(self.memory.validate()["errors"])

    def test_list_paginates_open_tasks_without_full_export(self):
        for i in range(3):
            self.add(str(i))
        result = subprocess.run([sys.executable, str(ROOT / "tools/project_memory.py"), "--root", str(self.root), "list", "--status", "planned", "--limit", "1", "--offset", "1"], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["total"], 3)
        self.assertEqual(len(data["tasks"]), 1)


if __name__ == "__main__":
    unittest.main()
