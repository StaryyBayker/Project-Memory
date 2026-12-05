"""Isolated routing/PM/worktree tests. No network, model calls or bot data."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

from tools.model_router import NAMESPACE, ROOT, Router, probe
from tools.project_memory import Memory, MemoryError, encoded, read_json


class ModelRouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="model-router-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "src").mkdir()
        (self.root / "src/example.py").write_text("value = 1\n", encoding="utf-8")
        self.memory = Memory(self.root)
        self.catalog = read_json(ROOT / "docs/model-router/catalog.json")
        self.client = read_json(ROOT / "docs/model-router/client.test-fixture.json")
        self.router = Router(self.memory, self.catalog, self.client)
        self.task = self.add("current")
        self.analysis = read_json(ROOT / "docs/model-router/example.json")
        self.analysis["files"] = ["src/example.py"]
        self.analysis["history_query"] = "synthetic regression"

    def add(self, key):
        record = self.memory.template("Synthetic regression " + key, key, "2026-10-27")
        record["evidence"] = [{"id": "E1", "path": "src/example.py", "sha256": None, "kind": "code", "note": "Synthetic fixture"}]
        return self.memory.save(record, 0)

    def current(self, model="gpt-6.1-terra", effort="high"):
        return {"model": model, "reasoning_effort": effort, "source": "synthetic observed metadata"}

    def decision(self, **updates):
        analysis = {**copy.deepcopy(self.analysis), **updates}
        return self.router.assess(self.task["task_id"], analysis, self.current())

    def run_data(self, decision, outcome="succeeded", model="gpt-6.1-terra", effort="high"):
        result = read_json(ROOT / "docs/model-router/run-example.json")
        result.update(run_id=str(uuid.uuid4()), decision_id=decision["decision_id"], model=model,
                      reasoning_effort=effort, model_source="synthetic observation", outcome=outcome,
                      finished_at="2026-10-27T12:01:00+00:00" if outcome != "running" else None, evidence=["E1"])
        return result

    def add_run(self, record, outcome="failed", config="terra-high", category="capability"):
        router = self.router
        analysis = copy.deepcopy(self.analysis)
        decision = router.assess(record["task_id"], analysis, self.current())
        saved = router.save_decision(decision, record["revision"])
        config = router.configs[config]
        data = self.run_data(decision, outcome, config["model"], config["reasoning_effort"])
        data.update(failure_category=category, failure_basis="Synthetic checked capability diagnosis")
        return router.record_run(record["task_id"], data, saved["revision"])

    def test_simple_terra_high_continues(self):
        d = self.decision()
        self.assertEqual(d["recommended"]["id"], "terra-high")
        self.assertEqual(d["action"], "continue_current")
        self.assertFalse(d["pause_before_changes"])

    def test_complex_terra_high_recommends_sol_before_risky_edit(self):
        d = self.decision(complexity="high", architecture=True, cross_component=True)
        self.assertEqual(d["recommended"]["id"], "sol-high")
        self.assertEqual(d["action"], "pause_for_switch")
        self.assertTrue(d["pause_before_changes"])
        self.assertFalse(d["automatic_switch"])

    def test_simple_sol_very_high_no_downshift(self):
        d = self.router.assess(self.task["task_id"], self.analysis, self.current("gpt-6.1-sol", "xhigh"))
        self.assertEqual(d["recommended"]["id"], "terra-high")
        self.assertEqual(d["action"], "continue_current")

    def test_unknown_model_and_effort_not_guessed(self):
        simple = self.router.assess(self.task["task_id"], self.analysis)
        self.assertIsNone(simple["current"]["model"])
        self.assertEqual(simple["action"], "continue_current_unknown")
        self.assertFalse(simple["pause_before_changes"])
        high = self.router.assess(self.task["task_id"], {**self.analysis, "risk": "high"})
        self.assertEqual(high["action"], "verify_current_before_changes")
        self.assertTrue(high["pause_before_changes"])
        with self.assertRaisesRegex(MemoryError, "source"):
            self.router.assess(self.task["task_id"], self.analysis, {**self.current(), "source": None})

    def test_no_tokens_cost_or_quota_fabricated(self):
        d = self.decision()
        self.assertEqual(set(d["metrics"].values()), {None})
        saved = self.router.save_decision(d, 1)
        data = self.run_data(d)
        data.update(model=None, reasoning_effort=None, model_source=None)
        saved = self.router.record_run(self.task["task_id"], data, saved["revision"])
        self.assertEqual(set(saved["extensions"][NAMESPACE]["runs"][0]["metrics"].values()), {None})
        data["run_id"] = str(uuid.uuid4())
        data["metrics"]["tokens"] = 123
        with self.assertRaisesRegex(MemoryError, "source"):
            self.router.record_run(self.task["task_id"], data, saved["revision"])

    def test_repeated_symptoms_are_not_same_cause_or_model_failure(self):
        old = self.add_run(self.add("old"))
        old = self.add_run(old)
        review = [{"task_id": old["task_id"], "relation": "symptom_only", "basis": "Similar surface symptom only"}]
        d = self.decision(history_review=review)
        self.assertEqual(d["recommended"]["id"], "terra-high")
        self.assertFalse(d["systemic_review"])
        review[0]["relation"] = "same_cause"
        review[0]["basis"] = "Synthetic cause reproduced and compared"
        d = self.decision(history_review=review)
        self.assertEqual(d["profile"], "deep")
        self.assertEqual(d["recommended"]["id"], "sol-xhigh")
        self.assertTrue(d["systemic_review"])

    def test_stale_evidence_never_establishes_model_inability(self):
        old = self.add_run(self.add("old"))
        old = self.add_run(old)
        (self.root / "src/example.py").write_text("value = 2\n", encoding="utf-8")
        review = [{"task_id": old["task_id"], "relation": "same_cause", "basis": "Historical cause was reproduced then"}]
        d = self.decision(history_review=review)
        self.assertEqual(d["recommended"]["id"], "terra-high")
        self.assertTrue(any("changed" in w for w in d["warnings"]))

    def test_strong_failure_requires_diagnosis_before_astra(self):
        old = self.add_run(self.add("old"), config="sol-xhigh")
        review = [{"task_id": old["task_id"], "relation": "same_cause", "basis": "Compared synthetic root causes"}]
        d = self.decision(history_review=review, failure={"category": "information", "basis": "Missing required information", "evidence": []})
        self.assertEqual(d["action"], "resolve_failure_cause")
        self.assertNotEqual(d["profile"], "exceptional")
        d = self.decision(history_review=review, failure={"category": "capability", "basis": "Other causes ruled out with fixture evidence", "evidence": ["E1"]})
        self.assertEqual(d["profile"], "exceptional")
        self.assertIsNone(d["recommended"])
        self.assertTrue(d["pause_before_changes"])
        self.catalog["models"][-1]["enabled"] = True
        self.router = Router(self.memory, self.catalog, self.client)
        d = self.decision(history_review=review, failure={"category": "capability", "basis": "Checked", "evidence": ["E1"]})
        self.assertEqual(d["recommended"]["id"], "astra-high")

    def test_current_task_runs_also_drive_reassessment(self):
        saved = self.add_run(self.task)
        saved = self.add_run(saved)
        self.assertEqual(self.decision()["profile"], "deep")

    def test_repeated_failed_attempts_request_systemic_investigation(self):
        old = self.add("old")
        old["attempts"] = [{"approach": "Patch symptom", "outcome": "failed", "reason": "Synthetic recurrence", "evidence": ["E1"]}] * 2
        self.memory.save(old, old["revision"])
        d = self.decision(history_review=[{"task_id": old["task_id"], "relation": "related", "basis": "Repeated failure should be investigated"}])
        self.assertEqual(d["profile"], "investigation")
        self.assertTrue(d["systemic_review"])

    def test_adding_model_needs_no_logic_change_and_unavailable_excluded(self):
        new = copy.deepcopy(self.catalog["models"][0])
        new.update(id="future-high", model="future-model", preference=1)
        self.catalog["models"].append(new)
        self.client["available_configs"].append(new["id"])
        router = Router(self.memory, self.catalog, self.client)
        self.assertEqual(router.assess(self.task["task_id"], self.analysis)["recommended"]["id"], "future-high")
        self.client["available_configs"].remove(new["id"])
        router = Router(self.memory, self.catalog, self.client)
        self.assertEqual(router.assess(self.task["task_id"], self.analysis)["recommended"]["id"], "terra-high")

    def test_unknown_or_no_availability(self):
        self.client["available_configs"] = None
        router = Router(self.memory, self.catalog, self.client)
        self.assertTrue(any("availability unknown" in w for w in router.assess(self.task["task_id"], self.analysis)["warnings"]))
        self.client["available_configs"] = []
        d = Router(self.memory, self.catalog, self.client).assess(self.task["task_id"], self.analysis)
        self.assertIsNone(d["recommended"])
        self.assertTrue(d["pause_before_changes"])

    def test_handoff_same_chat_unknown_context_and_new_chat_restore(self):
        d = self.decision(complexity="high", architecture=True)
        saved = self.router.save_decision(d, 1)
        before = self.memory.revisions(self.task["task_id"])[-1].read_bytes()
        out = self.router.handoff(self.task["task_id"], saved["revision"], "Need manual switch", ["Inspect chosen source", "Run isolated tests"])
        self.assertFalse(out["new_chat_required"])
        self.assertIsNone(out["context_preserved"])
        self.assertIn("git status", out["prompt"])
        self.assertIn(self.task["task_id"], out["prompt"])
        self.assertEqual(self.memory.revisions(self.task["task_id"])[-2].read_bytes(), before)
        out = self.router.handoff(self.task["task_id"], out["revision"], "User chose new chat", ["Restore and recheck"], True)
        restored = Memory(self.root).latest(self.task["task_id"])
        self.assertEqual(restored["revision"], out["revision"])
        self.assertIn("Это новый чат", out["prompt"])
        self.assertFalse(self.memory.validate()["errors"])

    def test_unfinished_run_resume_and_idempotence(self):
        d = self.decision()
        saved = self.router.save_decision(d, 1)
        data = self.run_data(d, "running")
        saved = self.router.record_run(self.task["task_id"], data, saved["revision"])
        old_path = self.memory.revisions(self.task["task_id"])[-1]
        old_bytes = old_path.read_bytes()
        self.assertEqual(self.router.record_run(self.task["task_id"], data, saved["revision"])["revision"], saved["revision"])
        data.update(outcome="interrupted", finished_at="2026-10-27T12:02:00+00:00")
        saved = self.router.record_run(self.task["task_id"], data, saved["revision"])
        self.assertEqual(old_path.read_bytes(), old_bytes)
        self.assertNotEqual(saved["status"], "completed")
        data["outcome"] = "succeeded"
        with self.assertRaisesRegex(MemoryError, "immutable"):
            self.router.record_run(self.task["task_id"], data, saved["revision"])

    def test_pm_revision_conflict_privacy_and_immutable_old_records(self):
        d = self.decision()
        self.memory.save(self.task, 1)
        with self.assertRaisesRegex(MemoryError, "Revision conflict"):
            self.router.save_decision(d, 1)
        d = self.decision()
        d["reasons"].append("sk-" + "x" * 30)
        with self.assertRaisesRegex(MemoryError, "secret"):
            self.router.save_decision(d, 2)
        self.assertEqual(len(self.memory.revisions(self.task["task_id"])), 2)

    def test_source_change_between_analysis_and_save_requires_reassessment(self):
        d = self.decision()
        (self.root / "src/example.py").write_text("value = 3\n", encoding="utf-8")
        with self.assertRaisesRegex(MemoryError, "source changed"):
            self.router.save_decision(d, 1)

    def test_saved_extension_is_validated_and_corrupt_analytics_refused(self):
        d = self.decision()
        saved = self.router.save_decision(d, 1)
        saved = self.router.record_run(self.task["task_id"], self.run_data(d), saved["revision"])
        self.router.validate_extension(saved)
        saved["extensions"][NAMESPACE]["runs"][0]["metrics"]["tokens"] = 999
        with self.assertRaisesRegex(MemoryError, "Terminal run"):
            self.memory.save(saved, saved["revision"])
        # Simulate external corruption in a temporary published file: the reader
        # must reject bad provenance too, even when the writer was bypassed.
        self.memory.local(self.memory.ref(saved)).write_bytes(encoded(saved))
        with self.assertRaisesRegex(MemoryError, "source"):
            self.router.validate_extension(saved)
        with self.assertRaisesRegex(MemoryError, "Snapshot hash mismatch"):
            self.decision()

    def test_saved_decision_does_not_revalidate_old_analysis_against_new_evidence(self):
        analysis = copy.deepcopy(self.analysis)
        analysis["failure"] = {"category": "capability", "basis": "Synthetic diagnosed failure", "evidence": ["E1"]}
        d = self.router.assess(self.task["task_id"], analysis)
        saved = self.router.save_decision(d, 1)
        saved["evidence"] = []
        saved = self.memory.save(saved, saved["revision"])
        self.router.validate_extension(saved)

    def test_no_search_support_still_uses_explicit_ids_with_warning(self):
        old = self.add("old")
        with mock.patch.object(self.memory, "search", side_effect=MemoryError("FTS unavailable")):
            d = self.decision(history_review=[{"task_id": old["task_id"], "relation": "related", "basis": "Selected via rg"}])
        self.assertTrue(d["warnings"])
        self.assertEqual(d["history"][0]["task_id"], old["task_id"])

    def test_probe_only_current_thread_metadata_and_no_default_guess(self):
        thread_id = str(uuid.uuid4())
        path = self.root / f"rollout-{thread_id}.jsonl"
        path.write_text(json.dumps({"type": "message", "payload": {"text": "private prompt"}}) + "\n" + json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol", "effort": "xhigh", "secret": "do not return"}}) + "\n", encoding="utf-8")
        result = probe(path, thread_id)
        self.assertEqual(result["current"]["reasoning_effort"], "xhigh")
        self.assertNotIn("private prompt", json.dumps(result))
        self.assertNotIn("do not return", json.dumps(result))
        self.assertIsNone(probe()["current"]["model"])
        with self.assertRaises(MemoryError):
            probe(path, str(uuid.uuid4()))

    def test_invalid_input_unknown_versions_and_result_without_evidence(self):
        with self.assertRaises(MemoryError):
            self.decision(complexity="magic")
        with self.assertRaises(MemoryError):
            self.decision(files=["runtime_data/live.db"])
        d = self.decision()
        saved = self.router.save_decision(d, 1)
        run = self.run_data(d)
        run["evidence"] = []
        with self.assertRaisesRegex(MemoryError, "evidence"):
            self.router.record_run(self.task["task_id"], run, saved["revision"])
        saved["extensions"][NAMESPACE]["schema_version"] = 2
        with self.assertRaisesRegex(MemoryError, "Unsupported"):
            self.memory.save(saved, saved["revision"])
        self.memory.local(self.memory.ref(saved)).write_bytes(encoded(saved))
        with self.assertRaisesRegex(MemoryError, "Unsupported"):
            self.decision()

    def prepare_parallel(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        git("init")
        git("add", "src/example.py")
        git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@example.invalid", "commit", "-m", "fixture")
        tasks = []
        for number, config in enumerate(("sol-high", "terra-high")):
            target = self.root / f"worktree-{number}"
            git("worktree", "add", "--detach", str(target), "HEAD")
            record = self.add(f"parallel-{number}")
            tasks.append({"task_id": record["task_id"], "config_id": config, "worktree": str(target), "write_paths": [f"src/part{number}.py"]})
        return {"authorized": True, "benefit": "Independent architecture and focused fix; scope disjoint", "tasks": tasks}

    def test_parallel_isolated_worktrees_mixed_models_payloads_without_launch(self):
        plan = self.prepare_parallel()
        result = self.router.parallel(plan)
        self.assertTrue(result["allowed"])
        self.assertFalse(result["launched"])
        self.assertEqual([p["model"] for p in result["spawn_payloads"]], ["gpt-6.1-sol", "gpt-6.1-terra"])
        self.assertTrue(all(p["fork_turns"] == "none" for p in result["spawn_payloads"]))
        processes = [subprocess.Popen([sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')", t["write_paths"][0], t["task_id"]], cwd=t["worktree"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for t in plan["tasks"]]
        for process in processes:
            _, error = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 0, error)
        for task in plan["tasks"]:
            self.assertEqual((Path(task["worktree"]) / task["write_paths"][0]).read_text(encoding="utf-8"), task["task_id"])
            self.assertFalse((self.root / task["write_paths"][0]).exists())

    def test_no_mixed_model_support_or_authorization_has_no_fake_delegation(self):
        plan = self.prepare_parallel()
        self.client["mixed_model_subagents"] = False
        result = Router(self.memory, self.catalog, self.client).parallel(plan)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["spawn_payloads"], [])
        plan["authorized"] = False
        result = self.router.parallel(plan)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["spawn_payloads"], [])

    def test_overlapping_scope_shared_memory_or_checkout_rejected(self):
        plan = self.prepare_parallel()
        plan["tasks"][0]["write_paths"] = ["src"]
        with self.assertRaisesRegex(MemoryError, "Overlapping"):
            self.router.parallel(plan)
        plan["tasks"][0]["write_paths"] = ["docs"]
        with self.assertRaisesRegex(MemoryError, "coordinator"):
            self.router.parallel(plan)
        plan["tasks"][0]["write_paths"] = ["src/part0.py"]
        plan["tasks"][1]["worktree"] = plan["tasks"][0]["worktree"]
        with self.assertRaisesRegex(MemoryError, "distinct"):
            self.router.parallel(plan)

    def test_dirty_parallel_worktree_rejected_without_deleting_anything(self):
        plan = self.prepare_parallel()
        marker = Path(plan["tasks"][0]["worktree"]) / "uncommitted.txt"
        marker.write_text("preserve", encoding="utf-8")
        with self.assertRaisesRegex(MemoryError, "start clean"):
            self.router.parallel(plan)
        self.assertEqual(marker.read_text(encoding="utf-8"), "preserve")

    def test_cli_fresh_process_route_save_and_pm_compatibility(self):
        draft = self.root / "analysis.json"
        draft.write_bytes(encoded(self.analysis))
        result = subprocess.run([sys.executable, str(ROOT / "tools/model_router.py"), "--root", str(self.root), "route", self.task["task_id"], "--analysis", str(draft), "--save", "--expected-revision", "1"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["saved_revision"], 2)
        validate = subprocess.run([sys.executable, str(ROOT / "tools/model_router.py"), "--root", str(self.root), "validate"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(validate.returncode, 0, validate.stderr)
        self.assertFalse(self.memory.validate()["errors"])


if __name__ == "__main__":
    unittest.main()
