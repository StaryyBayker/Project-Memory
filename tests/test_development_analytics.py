"""Synthetic PM/Router/Analytics integration; no production data or network."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid

from tools.development_analytics import (Analytics, NAMESPACE, event, extension, quality_payload,
                                         run_check, validate_extension)
from tools.model_router import Router, NAMESPACE as ROUTER
from tools.project_memory import Memory, MemoryError, ROOT, encoded, read_json


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="analytics-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "fixture.py").write_text("value = 1\n", encoding="utf-8")
        self.memory = Memory(self.root)
        self.a = Analytics(self.memory)
        self.catalog = read_json(ROOT / "docs/model-router/catalog.json")
        self.client = read_json(ROOT / "docs/model-router/client.test-fixture.json")
        self.router = Router(self.memory, self.catalog, self.client)
        self.analysis = read_json(ROOT / "docs/model-router/example.json")
        self.analysis.update(files=["fixture.py"], components=["synthetic"], history_query="synthetic")
        self.task = self.add("current")

    def add(self, key):
        r = self.memory.template("Synthetic " + key, key, "2026-10-27")
        r["evidence"] = [{"id": "E1", "path": "fixture.py", "sha256": None, "kind": "test", "note": "Synthetic check evidence"}]
        return self.memory.save(r, 0)

    def add_run(self, task=None, outcome="succeeded", model="gpt-6.1-terra", effort="high", legacy=False):
        task = self.memory.latest((task or self.task)["task_id"])
        decision = self.router.assess(task["task_id"], self.analysis)
        if legacy:
            decision.pop("analytics_feedback")
            decision["schema_version"] = 1
        task = self.router.save_decision(decision, task["revision"])
        data = read_json(ROOT / "docs/model-router/run-example.json")
        data.update(run_id=str(uuid.uuid4()), decision_id=decision["decision_id"], model=model,
                    reasoning_effort=effort, model_source="Synthetic fixture" if model or effort else None,
                    outcome=outcome, evidence=["E1"], finished_at=None if outcome == "running" else "2026-10-27T12:01:00+00:00")
        if legacy:
            with mock.patch("tools.development_analytics.append_snapshot"):
                task = self.router.record_run(task["task_id"], data, task["revision"])
        else:
            task = self.router.record_run(task["task_id"], data, task["revision"])
        return task, data

    def observe(self, run, dimension, value, *, task=None, origin="measured", **kwargs):
        r = self.memory.latest((task or self.task)["task_id"])
        p = quality_payload(dimension, value, "Synthetic observed result", **kwargs)
        e = event(r, "quality", p, run_id=run["run_id"] if run else None, origin=origin,
                  source="Synthetic fixture", evidence=["E1"])
        return self.a.record(r["task_id"], e, r["revision"])

    def measure(self, run, name, value, origin="measured", currency=None):
        from tools.development_analytics import METRICS
        r = self.memory.latest(self.task["task_id"])
        e = event(r, "measurement", {"name": name, "value": value, "unit": METRICS[name], "currency": currency, "basis": "Synthetic value"},
                  run_id=run["run_id"], origin=origin, source="Synthetic measurement")
        return self.a.record(r["task_id"], e, r["revision"])

    def test_automatic_atomic_snapshot_and_no_duplicate_run(self):
        r, run = self.add_run()
        self.assertEqual(len(extension(r)["events"]), 1)
        self.assertEqual(self.router.record_run(r["task_id"], run, r["revision"]), r)
        self.assertEqual(self.a.detail(r["task_id"])["recorded_runs"], 1)
        self.assertFalse(self.memory.validate()["errors"])

    def test_completion_is_not_quality(self):
        _, run = self.add_run()
        report = self.a.report()["summary"]
        self.assertEqual(report["outcomes"]["succeeded"], 1)
        self.assertEqual(report["test_results"]["passed"], 0)
        self.assertEqual(report["user_confirmed"], 0)
        self.assertEqual(report["stability_observed"], 0)
        self.assertEqual(report["sample"], "insufficient")
        self.assertIsNotNone(report["execution_success_wilson95"])

    def test_failed_retry_and_regression_keep_distinct_attempts(self):
        self.add_run(outcome="failed")
        _, run = self.add_run()
        self.observe(run, "tests", "passed", check_id="suite-1")
        self.observe(run, "regression", "detected")
        report = self.a.report()["summary"]
        self.assertEqual(report["runs"], 2)
        self.assertEqual(report["tasks"], 1)
        self.assertEqual(report["outcomes"]["failed"], 1)
        self.assertEqual(report["regressions"], 1)

    def test_recurrence_symptom_does_not_prove_cause(self):
        old, _ = self.add_run(task=self.add("old"))
        _, run = self.add_run()
        self.observe(run, "recurrence", "observed", related_task_id=old["task_id"], relation="symptom_only")
        report = self.a.report()
        self.assertEqual(report["recurrence_reviews"][0]["payload"]["relation"], "symptom_only")
        self.assertFalse(self.a.feedback("synthetic", "low")["signals"])

    def test_recurrence_attributes_only_reviewed_previous_run_and_is_reversible(self):
        old, old_run = self.add_run(task=self.add("previous-fix"), model="old-model", effort="high")
        _, current_run = self.add_run(model="investigating-model", effort="xhigh")
        self.observe(current_run, "recurrence", "observed", related_task_id=old["task_id"], related_run_id=old_run["run_id"], relation="symptom_only")
        self.assertEqual(self.a.report()["summary"]["fix_recurrences"], 0)
        self.observe(current_run, "recurrence", "observed", related_task_id=old["task_id"], related_run_id=old_run["run_id"], relation="same_cause")
        report = self.a.report()
        by_model = {g["model"]: g for g in report["groups"]}
        self.assertEqual(by_model["old-model"]["fix_recurrences"], 1)
        self.assertEqual(by_model["investigating-model"]["fix_recurrences"], 0)
        self.observe(current_run, "recurrence", "refuted", related_task_id=old["task_id"], related_run_id=old_run["run_id"], relation="same_cause")
        self.assertEqual(self.a.report()["summary"]["fix_recurrences"], 0)

    def test_same_task_recurrence_links_an_earlier_attempt(self):
        _, previous = self.add_run()
        _, current = self.add_run()
        self.observe(current, "recurrence", "observed", related_task_id=self.task["task_id"], related_run_id=previous["run_id"], relation="same_cause")
        self.assertEqual(self.a.report()["summary"]["fix_recurrences"], 1)

    def test_user_and_stability_require_provenance_and_interval(self):
        _, run = self.add_run()
        with self.assertRaisesRegex(MemoryError, "user provenance"):
            self.observe(run, "user_confirmation", "confirmed")
        with self.assertRaisesRegex(MemoryError, "interval"):
            self.observe(run, "stability", "stable")
        self.observe(run, "user_confirmation", "confirmed", origin="user")
        self.observe(run, "stability", "stable", observation_days=30)
        report = self.a.report()["summary"]
        self.assertEqual(report["user_confirmed"], 1)
        self.assertEqual(report["stability_observed"], 1)

    def test_refreshing_latest_hash_does_not_refresh_historical_quality(self):
        _, run = self.add_run()
        self.observe(run, "tests", "passed", check_id="old-check")
        (self.root / "fixture.py").write_text("changed = True\n", encoding="utf-8")
        r = self.memory.latest(self.task["task_id"])
        r["evidence"][0]["sha256"] = None
        self.memory.save(r, r["revision"])
        self.assertTrue(self.a.detail(r["task_id"])["runs"][0]["evidence_freshness"]["evidence"])

    def test_missing_metrics_unknown_model_and_new_model(self):
        self.add_run(model=None, effort=None)
        self.add_run(model="future-model-9", effort="future-effort")
        report = self.a.report()
        self.assertEqual(len(report["groups"]), 2)
        self.assertEqual(report["summary"]["measured_resources"]["tokens"], [])
        detail = self.a.detail(self.task["task_id"])
        self.assertIsNone(detail["runs"][0]["quality_status"]["user_confirmation"])
        self.assertIsNone(detail["runs"][0]["measured_metrics"]["tokens"])
        self.assertTrue(any(g["model"] is None for g in report["groups"]))
        self.assertFalse(self.a.feedback("synthetic", "low")["signals"])

    def test_measurements_separate_estimates_user_and_api_from_quota(self):
        _, run = self.add_run()
        self.measure(run, "tokens", 500, origin="ai_assessment")
        self.assertEqual(self.a.report()["summary"]["measured_resources"]["tokens"][0]["n"], 0)
        self.measure(run, "tokens", 100)
        self.measure(run, "api_cost", 0.25, currency="USD")
        self.measure(run, "codex_quota_percent", None)
        summary = self.a.report()["summary"]["measured_resources"]
        self.assertEqual(summary["tokens"][0]["mean"], 100)
        self.assertEqual(summary["api_cost"][0]["unit"], "USD")
        self.assertIsNone(summary["codex_quota_percent"][0]["mean"])

    def test_invalid_metrics_evidence_privacy_and_version_fail_closed(self):
        r, run = self.add_run()
        for value in (True, -1, float("inf"), 2.5):
            with self.assertRaises((MemoryError, ValueError)):
                self.measure(run, "tokens", value)
        e = event(r, "quality", quality_payload("regression", "detected", "Synthetic"), run_id=run["run_id"], source="Fixture", evidence=["E9"])
        with self.assertRaisesRegex(MemoryError, "evidence"):
            self.a.record(r["task_id"], e, r["revision"])
        e["evidence"] = ["E1"]
        e["schema_version"] = 99
        with self.assertRaisesRegex(MemoryError, "version"):
            self.a.record(r["task_id"], e, r["revision"])
        e["schema_version"] = 1
        e["source"] = "sk-" + "x" * 25
        with self.assertRaisesRegex(MemoryError, "secret"):
            self.a.record(r["task_id"], e, r["revision"])

    def test_idempotency_collision_and_optimistic_concurrency(self):
        r, _ = self.add_run()
        e = event(r, "profile", {"category": "synthetic", "complexity": "low", "basis": "Fixture", "execution_mode": "parallel", "subagents": 2}, source="Fixture")
        saved = self.a.record(r["task_id"], e, r["revision"])
        self.assertEqual(self.a.record(r["task_id"], e, r["revision"]), saved)
        altered = copy.deepcopy(e)
        altered["payload"]["subagents"] = 3
        with self.assertRaisesRegex(MemoryError, "collision"):
            self.a.record(r["task_id"], altered, saved["revision"])
        altered["event_id"] = str(uuid.uuid4())
        with self.assertRaisesRegex(MemoryError, "Revision conflict"):
            self.a.record(r["task_id"], altered, r["revision"])

    def test_pm_writer_prevents_erasing_or_changing_events(self):
        r, _ = self.add_run()
        changed = copy.deepcopy(r)
        changed["extensions"][NAMESPACE]["events"] = []
        with self.assertRaisesRegex(MemoryError, "append-only"):
            self.memory.save(changed, r["revision"])
        changed["extensions"].pop(NAMESPACE)
        with self.assertRaisesRegex(MemoryError, "remove"):
            self.memory.save(changed, r["revision"])

    def test_legacy_migration_preserves_every_byte_and_reports(self):
        r, run = self.add_run(outcome="running", legacy=True)
        run.update(outcome="succeeded", finished_at="2026-10-27T12:01:00+00:00")
        with mock.patch("tools.development_analytics.append_snapshot"):
            r = self.router.record_run(r["task_id"], run, r["revision"])
        before = {p: p.read_bytes() for p in self.memory.revisions(r["task_id"])}
        report = self.a.detail(r["task_id"])
        self.assertEqual(len(report["events"]), 2)
        self.assertEqual(report["recorded_runs"], 1)
        saved = self.a.migrate(r["task_id"], r["revision"])
        self.assertEqual(len(extension(saved)["events"]), 2)
        self.assertEqual(self.a.migrate(r["task_id"], saved["revision"]), saved)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(report["runs"], self.a.detail(r["task_id"])["runs"])
        self.router.validate_extension(saved)

    def test_interruption_remains_open_and_never_inferred_failed(self):
        r, run = self.add_run(outcome="running")
        self.observe(run, "tests", "running", check_id="killed-process")
        fresh = Analytics(Memory(self.root)).report()["summary"]
        self.assertEqual(fresh["outcomes"]["running"], 1)
        self.assertEqual(fresh["outcomes"]["failed"], 0)
        self.assertEqual(fresh["test_results"]["running"], 1)
        run.update(outcome="interrupted", finished_at="2026-10-27T12:01:00+00:00")
        current = self.memory.latest(r["task_id"])
        self.router.record_run(r["task_id"], run, current["revision"])
        self.assertEqual(self.a.report()["summary"]["outcomes"]["interrupted"], 1)

    def test_atomic_failure_leaves_previous_revision_complete(self):
        r, _ = self.add_run()
        item = event(r, "profile", {"category": None, "complexity": None, "basis": "Unknown", "execution_mode": None, "subagents": None}, source="Fixture")
        with mock.patch("tools.project_memory.os.replace", side_effect=OSError("Synthetic power interruption")):
            with self.assertRaises(OSError):
                self.a.record(r["task_id"], item, r["revision"])
        self.assertEqual(self.memory.latest(r["task_id"]), r)
        self.assertFalse(self.memory.validate()["errors"])

    def test_real_concurrent_cli_writers_preserve_one_winner(self):
        r, _ = self.add_run()
        item = event(r, "profile", {"category": None, "complexity": None, "basis": "Unknown", "execution_mode": None, "subagents": None}, source="Fixture")
        inputs = []
        for i in range(2):
            e = {**item, "event_id": str(uuid.uuid4())}
            path = self.root / f"input{i}.json"
            path.write_bytes(encoded(e))
            inputs.append(path)
        processes = [subprocess.Popen([sys.executable, str(ROOT / "tools/development_analytics.py"), "--root", str(self.root), "record", r["task_id"], "--expected-revision", str(r["revision"]), "--file", str(p)], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for p in inputs]
        results = [p.communicate(timeout=30) for p in processes]
        self.assertEqual(sorted(p.returncode for p in processes), [0, 2], results)
        self.assertEqual(self.memory.latest(r["task_id"])["revision"], r["revision"] + 1)
        self.assertFalse(self.memory.validate()["errors"])

    def test_run_check_success_failure_and_exact_retry(self):
        r, run = self.add_run()
        for code in (0, 3):
            result = run_check(self.a, r["task_id"], run["run_id"], f"exit-{code}", [sys.executable, "-c", f"raise SystemExit({code})"], ["E1"])
            self.assertEqual(result["event"]["payload"]["value"], "passed" if code == 0 else "failed")
            self.assertTrue(result["executed"])
            self.assertFalse(run_check(self.a, r["task_id"], run["run_id"], f"exit-{code}", ["should-never-run"], ["E1"])["executed"])
        self.assertEqual(self.a.report()["summary"]["test_results"]["running"], 0)

    def test_run_check_launch_failure_is_interrupted(self):
        r, run = self.add_run()
        result = run_check(self.a, r["task_id"], run["run_id"], "launch", [str(self.root / "missing-program")], ["E1"])
        self.assertEqual(result["event"]["payload"]["value"], "interrupted")

    def test_report_periods_categories_and_pm_cli_integration(self):
        self.add_run()
        self.assertEqual(self.a.report(since="2026-10-28")["summary"]["runs"], 0)
        self.assertEqual(self.a.report(category="synthetic", complexity="low")["summary"]["runs"], 1)
        with self.assertRaises(MemoryError):
            self.a.report(since="2026-11-01", until="2026-10-01")
        result = subprocess.run([sys.executable, str(ROOT / "tools/project_memory.py"), "--root", str(self.root), "analytics", "--since", "2026-10-01"], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["summary"]["runs"], 1)

    def test_catalog_future_model_and_effort_need_no_analytics_branch(self):
        future = copy.deepcopy(self.catalog["models"][0])
        future.update(id="future", model="future-generation", reasoning_effort="deep-future", preference=1)
        self.catalog["models"].append(future)
        self.client["available_configs"].append("future")
        router = Router(self.memory, self.catalog, self.client)
        decision = router.assess(self.task["task_id"], self.analysis)
        self.assertEqual(decision["recommended"]["model"], "future-generation")

    def test_router_feedback_is_versioned_explainable_and_advisory(self):
        for i in range(10):
            self.add_run(task=self.add(f"failure-{i}"), outcome="failed")
        feedback = self.a.feedback("synthetic", "low")
        self.assertEqual(feedback["signals"][0]["action"], "review_failures")
        d = self.router.assess(self.task["task_id"], self.analysis)
        self.assertEqual(d["schema_version"], 2)
        self.assertTrue(d["systemic_review"])
        self.assertFalse(d["analytics_feedback"]["automatic_policy_change"])
        self.assertEqual(d["recommended"]["id"], "terra-high")
        saved = self.router.save_decision(d, self.task["revision"])
        self.router.validate_extension(saved)
        self.assertTrue(any("Analytics advisory" in w for w in d["warnings"]))

    def test_duplicate_attempts_do_not_create_large_sample(self):
        for _ in range(11):
            self.add_run(outcome="failed")
        self.assertFalse(self.a.feedback("synthetic", "low")["signals"])

    def test_tasks_without_runs_are_visible_but_not_model_successes(self):
        report = self.a.report()
        self.assertEqual(report["summary"]["runs"], 0)
        self.assertIsNone(report["summary"]["execution_success_fraction"])
        self.assertEqual(report["tasks_without_runs"][0]["task_id"], self.task["task_id"])

    def test_quota_adapter_drops_account_ids_and_never_computes_task_delta(self):
        from tools.development_analytics import quota_payload
        r, _ = self.add_run()
        raw = {"accountId": "do-not-store", "rateLimitsByLimitId": {"codex": {
            "primary": {"usedPercent": 40, "windowDurationMins": 300, "resetsAt": 1234},
            "secondary": None, "credits": {"balance": "private"}}}}
        payload = quota_payload(raw)
        self.assertNotIn("private", str(payload))
        self.assertNotIn("do-not-store", str(payload))
        e = event(r, "quota_snapshot", payload, origin="measured", source="Documented account/rateLimits/read")
        self.a.record(r["task_id"], e, r["revision"])
        report = self.a.report()
        self.assertEqual(len(report["account_quota_snapshots"]), 1)
        self.assertEqual(report["summary"]["measured_resources"]["codex_quota_percent"], [])

    def test_economy_candidate_needs_distinct_confirmed_stable_tasks(self):
        for i in range(10):
            r, run = self.add_run(task=self.add(f"stable-{i}"))
            self.observe(run, "user_confirmation", "confirmed", task=r, origin="user")
            self.observe(run, "stability", "stable", task=r, observation_days=30)
            self.observe(run, "tests", "passed", task=r, check_id="verified-suite")
        signals = self.a.feedback("synthetic", "low")["signals"]
        self.assertEqual(signals[0]["action"], "review_economy_candidate")
        self.assertFalse(self.a.feedback(None, "low")["signals"])
        self.assertFalse(self.a.feedback("synthetic", "unknown")["signals"])
        (self.root / "fixture.py").write_text("changed = True\n", encoding="utf-8")
        self.assertFalse(self.a.feedback("synthetic", "low")["signals"])

    def test_run_check_cli_preserves_subprocess_flags_and_failure_exit(self):
        r, run = self.add_run()
        result = subprocess.run([sys.executable, str(ROOT / "tools/development_analytics.py"), "--root", str(self.root), "run-check", r["task_id"], "--run-id", run["run_id"], "--check-id", "cli-flags", "--evidence", "E1", "--", sys.executable, "-c", "raise SystemExit(4)"], capture_output=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["returncode"], 4)

    def test_migration_unsupported_namespace_and_corrupt_snapshot(self):
        r, _ = self.add_run()
        bad = copy.deepcopy(r)
        bad["extensions"]["development_analytics.v2"] = {}
        with self.assertRaisesRegex(MemoryError, "Unsupported Analytics"):
            self.memory.save(bad, r["revision"])
        bad = copy.deepcopy(r)
        bad["extensions"][NAMESPACE]["events"][0]["payload"]["snapshot_sha256"] = "0" * 64
        with self.assertRaisesRegex(MemoryError, "hash mismatch"):
            self.memory.save(bad, r["revision"])

    def test_feedback_does_not_relax_deep_or_exceptional_rules(self):
        decision = self.router.assess(self.task["task_id"], {**self.analysis, "risk": "high"})
        self.assertEqual(decision["profile"], "deep")
        self.assertEqual(decision["recommended"]["id"], "sol-xhigh")
        self.assertFalse(decision["automatic_switch"])


if __name__ == "__main__":
    unittest.main()
