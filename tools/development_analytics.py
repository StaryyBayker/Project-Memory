"""Offline Development Analytics over immutable Project Memory revisions.

No second task store, daemon, client log scraping, model calls or bot imports.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import math
from pathlib import Path
import subprocess
import sys
import time
import uuid

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.project_memory import Memory, MemoryError, ROOT, digest, encoded, now, read_json

NAMESPACE = "development_analytics.v1"
ROUTER = "model_router.v1"
ORIGINS = {"measured", "user", "ai_assessment", "legacy_unclassified"}
KINDS = {"run_snapshot", "quality", "measurement", "profile", "quota_snapshot"}
FIELDS = {"schema_version", "event_id", "task_id", "task_revision", "run_id", "occurred_at",
          "kind", "origin", "source", "evidence", "payload"}
QUALITY = {"tests": {"running", "passed", "failed", "interrupted", "not_run"},
           "user_confirmation": {"confirmed", "rejected", "unknown"},
           "stability": {"stable", "unstable", "unknown"},
           "regression": {"detected", "not_observed", "unknown"},
           "recurrence": {"observed", "refuted", "unknown"}}
METRICS = {"tokens": "tokens", "duration_seconds": "seconds", "api_cost": "currency",
           "codex_quota_percent": "percent"}


def require(condition, message):
    if not condition:
        raise MemoryError(message)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def stamp(value):
    require(isinstance(value, str), "Timestamp must be a string")
    result = dt.datetime.fromisoformat(value)
    require(result.tzinfo is not None, "Timestamp needs timezone")
    return result


def identity(value):
    require(isinstance(value, str) and str(uuid.UUID(value)) == value, "Expected canonical UUID")


def number(value):
    return type(value) in {int, float} and math.isfinite(value) and value >= 0


def extension(record):
    ext = copy.deepcopy(record["extensions"].get(NAMESPACE, {"schema_version": 1, "events": []}))
    require(isinstance(ext, dict) and set(ext) == {"schema_version", "events"}
            and type(ext["schema_version"]) is int and ext["schema_version"] == 1
            and isinstance(ext["events"], list), "Unsupported Analytics extension; do not overwrite")
    return ext


def event(record, kind, payload, *, run_id=None, origin="ai_assessment", source,
          evidence=(), event_id=None, occurred_at=None):
    return {"schema_version": 1, "event_id": event_id or str(uuid.uuid4()),
            "task_id": record["task_id"], "task_revision": record["revision"],
            "run_id": run_id, "occurred_at": occurred_at or now(), "kind": kind,
            "origin": origin, "source": source, "evidence": list(evidence), "payload": payload}


def snapshot_event(record, run, revision):
    sha = digest(encoded(run))
    eid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"vitoha:{record['task_id']}:{run['run_id']}:{sha}"))
    result = event(record, "run_snapshot", {"router_revision": revision, "snapshot_sha256": sha},
                   run_id=run["run_id"], origin="measured", source="Project Memory Router snapshot reference",
                   event_id=eid, occurred_at=run["recorded_at"])
    result["task_revision"] = run["task_revision"]
    return result


def append_snapshot(record, run, revision):
    """Called by Router before its one atomic PM save; old snapshots stay intact."""
    ext = extension(record)
    item = snapshot_event(record, run, revision)
    if not any(e["event_id"] == item["event_id"] for e in ext["events"]):
        ext["events"].append(item)
    record["extensions"][NAMESPACE] = ext


def validate_feedback(memory, feedback):
    require(isinstance(feedback, dict) and set(feedback) == {"schema_version", "kind", "category", "complexity", "signals", "tasks", "source_sha256", "automatic_policy_change", "systemic_review", "warning"}
            and type(feedback["schema_version"]) is int and feedback["schema_version"] == 1
            and feedback["kind"] == "development-analytics.feedback" and feedback["automatic_policy_change"] is False
            and type(feedback["systemic_review"]) is bool and text(feedback["warning"]), "Invalid Analytics feedback")
    require(isinstance(feedback["tasks"], list) and isinstance(feedback["signals"], list), "Invalid feedback references")
    require(feedback["source_sha256"] == digest(encoded(feedback["tasks"])), "Feedback fingerprint mismatch")
    for ref in feedback["tasks"]:
        require(isinstance(ref, dict) and set(ref) == {"task_id", "revision", "path", "sha256"}, "Invalid feedback context")
        require(type(ref["revision"]) is int and ref["revision"] >= 1, "Invalid feedback revision")
        path = memory.task_dir(ref["task_id"]) / f"{ref['revision']:06d}.json"
        require(ref["path"] == path.relative_to(memory.root).as_posix() and path.is_file()
                and digest(path.read_bytes()) == ref["sha256"], "Feedback source changed/missing")
    for signal in feedback["signals"]:
        require(isinstance(signal, dict) and set(signal) == {"model", "reasoning_effort", "action", "basis"}
                and text(signal["model"]) and text(signal["reasoning_effort"])
                and signal["action"] in {"review_failures", "review_economy_candidate"}
                and isinstance(signal["basis"], dict) and signal["basis"].get("tasks", 0) >= 10, "Invalid advisory signal")


def validate_extension(memory, record):
    """Also invoked by the PM writer/validator: malformed extensions fail closed."""
    if NAMESPACE not in record["extensions"]:
        if record["revision"] > 1:
            path = memory.task_dir(record["task_id"]) / f"{record['revision'] - 1:06d}.json"
            require(not path.exists() or NAMESPACE not in read_json(path)["extensions"], "Cannot remove Analytics history")
        return
    ext = extension(record)
    ids = set()
    contexts = {record["revision"]: record}

    def context(revision):
        if revision not in contexts:
            contexts[revision] = read_json(memory.task_dir(record["task_id"]) / f"{revision:06d}.json")
        return contexts[revision]

    for item in ext["events"]:
        require(isinstance(item, dict) and set(item) == FIELDS, "Invalid Analytics event fields")
        require(type(item["schema_version"]) is int and item["schema_version"] == 1, "Unsupported Analytics event version")
        identity(item["event_id"])
        require(item["event_id"] not in ids, "Duplicate Analytics event ID")
        ids.add(item["event_id"])
        require(item["task_id"] == record["task_id"], "Event task mismatch")
        rev = item["task_revision"]
        require(type(rev) is int and 1 <= rev <= record["revision"], "Invalid event context revision")
        source_record = context(rev)
        require(item["kind"] in KINDS and item["origin"] in ORIGINS and text(item["source"]), "Invalid event provenance")
        stamp(item["occurred_at"])
        if item["run_id"] is not None:
            identity(item["run_id"])
            require(any(r["run_id"] == item["run_id"] for r in record["extensions"].get(ROUTER, {}).get("runs", [])), "Unknown event run")
        require(isinstance(item["evidence"], list) and all(isinstance(e, str) for e in item["evidence"])
                and set(item["evidence"]) <= {e["id"] for e in source_record["evidence"]}, "Unknown event evidence")
        p = item["payload"]
        require(isinstance(p, dict), "Event payload must be an object")
        if item["kind"] == "run_snapshot":
            require(set(p) == {"router_revision", "snapshot_sha256"} and item["run_id"] is not None, "Invalid snapshot reference")
            require(type(p["router_revision"]) is int and rev < p["router_revision"] <= record["revision"], "Invalid snapshot revision")
            runs = context(p["router_revision"])["extensions"].get(ROUTER, {}).get("runs", [])
            run = next((r for r in runs if r["run_id"] == item["run_id"]), None)
            require(run is not None and digest(encoded(run)) == p["snapshot_sha256"], "Snapshot hash mismatch")
            require(item == snapshot_event(source_record, run, p["router_revision"]), "Invalid deterministic snapshot event")
        elif item["kind"] == "quality":
            require(set(p) == {"dimension", "value", "check_id", "related_task_id", "related_run_id", "relation", "basis", "observation_days"}, "Invalid quality fields")
            require(p["dimension"] in QUALITY and p["value"] in QUALITY[p["dimension"]] and text(p["basis"]), "Invalid quality observation")
            require(item["run_id"] is not None or p["dimension"] == "recurrence", "Quality observation needs a run; task-scoped recurrence is supported")
            require(p["check_id"] is None or text(p["check_id"]), "Invalid check ID")
            require(p["dimension"] != "tests" or text(p["check_id"]), "Tests need a stable check ID")
            require(p["relation"] in {None, "unknown", "symptom_only", "same_cause"}, "Invalid causal relation")
            require(p["observation_days"] is None or number(p["observation_days"]), "Invalid observation interval")
            require(p["dimension"] != "user_confirmation" or item["origin"] == "user", "User confirmation requires user provenance")
            if p["value"] not in {"unknown", "not_run", "running"}:
                require(item["evidence"], "Quality outcome requires evidence")
            if p["dimension"] == "stability" and p["value"] == "stable":
                require(p["observation_days"] is not None and p["observation_days"] > 0, "Stability needs an explicit observation interval")
            if p["dimension"] == "recurrence":
                require(p["related_task_id"] is not None and p["relation"] is not None, "Recurrence needs reviewed task/relation")
            if p["related_task_id"] is not None:
                memory.task_dir(p["related_task_id"])
                require(memory.revisions(p["related_task_id"]), "Unknown related task")
                require(p["related_task_id"] != record["task_id"] or p["related_run_id"] is not None
                        and p["related_run_id"] != item["run_id"], "Same-task recurrence needs a distinct earlier run")
            if p["related_run_id"] is not None:
                identity(p["related_run_id"])
                require(p["related_task_id"] is not None and p["dimension"] == "recurrence", "Related run needs recurrence task")
                related = read_json(memory.revisions(p["related_task_id"])[-1])
                require(any(r["run_id"] == p["related_run_id"] for r in related["extensions"].get(ROUTER, {}).get("runs", [])), "Unknown related run")
        elif item["kind"] == "measurement":
            require(set(p) == {"name", "value", "unit", "currency", "basis"} and p["name"] in METRICS, "Invalid metric fields")
            require(item["run_id"] is not None and p["unit"] == METRICS[p["name"]] and text(p["basis"]), "Invalid metric scope/unit")
            require(p["value"] is None or number(p["value"]), "Invalid metric value")
            require(p["name"] != "tokens" or p["value"] is None or type(p["value"]) is int, "Tokens must be integer")
            require(p["name"] != "codex_quota_percent" or p["value"] is None or p["value"] <= 100, "Invalid quota percent")
            require((p["name"] == "api_cost" and text(p["currency"])) or (p["name"] != "api_cost" and p["currency"] is None), "API cost requires currency; quota is separate")
        elif item["kind"] == "profile":
            require(set(p) == {"category", "complexity", "basis", "execution_mode", "subagents"}, "Invalid profile fields")
            require((p["category"] is None or text(p["category"])) and p["complexity"] in {None, "unknown", "low", "medium", "high"}
                    and text(p["basis"]), "Invalid task assessment")
            require(p["execution_mode"] in {None, "sequential", "parallel", "mixed"}, "Invalid execution mode")
            require(p["subagents"] is None or type(p["subagents"]) is int and p["subagents"] >= 0, "Invalid subagent count")
        else:
            require(item["run_id"] is None and item["origin"] == "measured" and set(p) == {"windows"}
                    and isinstance(p["windows"], list), "Quota snapshots are account-scoped")
            for window in p["windows"]:
                require(isinstance(window, dict) and set(window) == {"limit_id", "window_minutes", "used_percent", "resets_at"}
                        and text(window["limit_id"]), "Invalid quota window")
                require(window["used_percent"] is None or number(window["used_percent"]) and window["used_percent"] <= 100, "Invalid account usage")
                require(window["window_minutes"] is None or type(window["window_minutes"]) is int and window["window_minutes"] > 0, "Invalid quota duration")
                require(window["resets_at"] is None or type(window["resets_at"]) is int and window["resets_at"] >= 0, "Invalid reset time")

    # Generic PM save cannot erase or change already published Analytics events.
    if record["revision"] > 1:
        path = memory.task_dir(record["task_id"]) / f"{record['revision'] - 1:06d}.json"
        previous = read_json(path) if path.exists() else None
        if previous and NAMESPACE in previous["extensions"]:
            old = extension(previous)["events"]
            require(ext["events"][:len(old)] == old, "Analytics events are append-only; add a correction event")


class Analytics:
    def __init__(self, memory):
        self.memory = memory

    def record(self, task_id, item, expected_revision):
        record = self.memory.latest(task_id)
        ext = extension(record)
        previous = next((e for e in ext["events"] if e["event_id"] == item.get("event_id")), None)
        if previous is not None:
            require(previous == item, "Event ID collision: payload differs")
            return record  # exact retry, even after a lost acknowledgement
        require(record["revision"] == expected_revision, "Revision conflict: read latest before appending")
        require(item["task_revision"] == record["revision"], "New observation must use current task context")
        ext["events"].append(copy.deepcopy(item))
        record["extensions"][NAMESPACE] = ext
        return self.memory.save(record, expected_revision)

    def snapshots(self, record):
        seen, result = set(), []
        for path in self.memory.revisions(record["task_id"]):
            past = read_json(path)
            for run in past["extensions"].get(ROUTER, {}).get("runs", []):
                key = (run["run_id"], digest(encoded(run)))
                if key not in seen:
                    result.append((snapshot_event(past, run, past["revision"]), run))
                    seen.add(key)
        return result

    def migrate(self, task_id, expected_revision):
        record = self.memory.latest(task_id)
        require(record["revision"] == expected_revision, "Revision conflict")
        ext = extension(record)
        ids = {e["event_id"] for e in ext["events"]}
        ext["events"].extend(e for e, _ in self.snapshots(record) if e["event_id"] not in ids)
        if ext == extension(record):
            return record
        record["extensions"][NAMESPACE] = ext
        return self.memory.save(record, expected_revision)

    def detail(self, task_id):
        record = self.memory.latest(task_id)
        validate_extension(self.memory, record)
        # Validate legacy Router snapshots without requiring their model in today's catalog.
        from tools.model_router import Router
        router = Router(self.memory, read_json(ROOT / "docs/model-router/catalog.json"), read_json(ROOT / "docs/model-router/client.json"))
        router.validate_extension(record)
        snapshots = self.snapshots(record)
        latest = {}
        for _, run in snapshots:
            latest[run["run_id"]] = run
        stored = extension(record)["events"]
        ids = {e["event_id"] for e in stored}
        events = stored + [e for e, _ in snapshots if e["event_id"] not in ids]
        profiles = [e for e in events if e["kind"] == "profile"]
        decisions = record["extensions"].get(ROUTER, {}).get("decisions", [])
        analysis = decisions[-1]["analysis"] if decisions else None
        profile = profiles[-1]["payload"] if profiles else {
            "category": (analysis["components"][0] if analysis and analysis["components"] else None),
            "complexity": analysis["complexity"] if analysis else None,
            "basis": "Latest Router assessment; first component is the fallback primary category" if analysis else None,
            "execution_mode": None, "subagents": None}
        rows = []
        for run in latest.values():
            run_decision = next(d for d in decisions if d["decision_id"] == run["decision_id"])
            run_analysis = run_decision["analysis"]
            run_profile = profile if profiles else {**profile,
                "category": run_analysis["components"][0] if run_analysis["components"] else None,
                "complexity": run_analysis["complexity"]}
            observations = [e for e in events if e["run_id"] == run["run_id"]]
            quality, tests, measurements = {}, {}, {}
            for e in observations:
                p = e["payload"]
                if e["kind"] == "quality":
                    if p["dimension"] == "tests":
                        tests[p["check_id"]] = e
                    else:
                        quality[p["dimension"]] = e
                elif e["kind"] == "measurement":
                    measurements[p["name"]] = e
            # Refreshing latest evidence must not silently refresh old quality claims.
            changes = list(self.memory.freshness(record)["evidence"])
            for revision, refs in [(run["task_revision"], run["evidence"]),
                                   *[(e["task_revision"], e["evidence"]) for e in [*tests.values(), *quality.values()]]]:
                context = read_json(self.memory.task_dir(task_id) / f"{revision:06d}.json")
                selected = {**context, "evidence": [e for e in context["evidence"] if e["id"] in refs]}
                for change in self.memory.freshness(selected)["evidence"]:
                    if change not in changes:
                        changes.append(change)
            rows.append({"task_id": task_id, "run_id": run["run_id"], "model": run["model"],
                         "reasoning_effort": run["reasoning_effort"], "model_source": run["model_source"],
                         "recommended": run["recommended"], "started_at": run["started_at"], "finished_at": run["finished_at"],
                         "outcome": run["outcome"], "failure_category": run["failure_category"], "failure_basis": run["failure_basis"],
                         "switch_occurred": run["switch_occurred"], "switch_reason": run["switch_reason"],
                         "category": run_profile["category"], "complexity": run_profile["complexity"],
                         "execution_mode": profile["execution_mode"], "subagents": profile["subagents"],
                         "tests": list(tests.values()), "quality": quality, "measurements": measurements,
                         "quality_status": {dimension: quality[dimension]["payload"]["value"] if dimension in quality else None
                                            for dimension in QUALITY if dimension != "tests"},
                         "measured_metrics": {name: measurements[name]["payload"]["value"]
                                              if name in measurements and measurements[name]["origin"] == "measured" else None
                                              for name in METRICS},
                         "later_recurrences": [],
                         "legacy_metrics": {"values": run["metrics"], "sources": run["metric_sources"], "origin": "legacy_unclassified"},
                         "evidence_freshness": {
                             "evidence": changes,
                             "historical_snapshots_preserved": sum(c.get("snapshot") == "verified" for c in changes),
                             "damaged_snapshots": sum(c.get("snapshot") == "damaged" for c in changes),
                             "meaning": "Verified CAS preserves historical bytes; working-tree drift still limits current conclusions",
                         }})
        return {"task_id": task_id, "revision": record["revision"], "path": self.memory.ref(record),
                "occurred_on": record["occurred_on"], "status": record["status"], "profile": profile,
                "recorded_attempts": len(record["attempts"]), "recorded_runs": len(rows),
                "checks": record["checks"], "related": record["related"], "events": events, "runs": rows}

    @staticmethod
    def aggregate(rows):
        counts = {name: 0 for name in ("succeeded", "failed", "running", "interrupted", "blocked", "unknown")}
        for row in rows:
            counts[row["outcome"]] += 1
        tests = [e["payload"]["value"] for r in rows for e in r["tests"]]
        def q(row, dim, value):
            e = row["quality"].get(dim)
            return bool(e and e["payload"]["value"] == value)
        confirmed = sum(q(r, "user_confirmation", "confirmed") for r in rows)
        stable = sum(q(r, "stability", "stable") for r in rows)
        regressions = sum(q(r, "regression", "detected") for r in rows)
        recurrence = sum(q(r, "recurrence", "observed") for r in rows)
        fix_recurrences = sum(bool(r["later_recurrences"]) for r in rows)
        supported = {r["task_id"] for r in rows if r["outcome"] == "succeeded" and q(r, "user_confirmation", "confirmed")
                     and any(e["payload"]["value"] == "passed" and e["origin"] in {"measured", "user"} for e in r["tests"])
                     and not any(e["payload"]["value"] in {"failed", "running", "interrupted"} for e in r["tests"])
                     and q(r, "stability", "stable") and r["quality"]["stability"]["origin"] in {"measured", "user"}
                     and not q(r, "regression", "detected") and not q(r, "recurrence", "observed")
                     and not r["later_recurrences"]
                     and not r["evidence_freshness"]["evidence"]}
        measured = {}
        for name in METRICS:
            values = [r["measurements"][name] for r in rows if name in r["measurements"]]
            # Never combine currencies, estimates, user values or unclassified legacy metrics.
            units = sorted({e["payload"]["currency"] or METRICS[name] for e in values})
            measured[name] = [{"unit": unit,
                               "n": len(v := [e["payload"]["value"] for e in values if e["origin"] == "measured"
                                            and (e["payload"]["currency"] or METRICS[name]) == unit and e["payload"]["value"] is not None]),
                               "mean": sum(v) / len(v) if v else None} for unit in units]
        n = counts["succeeded"] + counts["failed"]
        interval = None
        if n:
            p, z = counts["succeeded"] / n, 1.96
            center = (p + z*z/(2*n)) / (1+z*z/n)
            half = z*math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / (1+z*z/n)
            interval = [max(0, center-half), min(1, center+half)]
        tasks = len({r["task_id"] for r in rows})
        return {"runs": len(rows), "tasks": tasks, "outcomes": counts,
                "execution_success_fraction": counts["succeeded"] / n if n else None,
                "execution_success_wilson95": interval, "sample": "insufficient" if tasks < 10 else "observational",
                "test_results": {v: tests.count(v) for v in sorted(QUALITY["tests"])},
                "quality_origins": {origin: sum(e["origin"] == origin for r in rows for e in [*r["tests"], *r["quality"].values()]) for origin in sorted(ORIGINS)},
                "user_confirmed": confirmed, "stability_observed": stable, "regressions": regressions,
                "confirmed_stable_tasks": len(supported),
                "stale_evidence_runs": sum(bool(r["evidence_freshness"]["evidence"]) for r in rows),
                "recurrences_reported": recurrence, "fix_recurrences": fix_recurrences, "measured_resources": measured}

    def report(self, *, since=None, until=None, category=None, complexity=None, exclude_task=None):
        lower = dt.date.fromisoformat(since) if since else None
        upper = dt.date.fromisoformat(until) if until else None
        require(not lower or not upper or lower <= upper, "Invalid date interval")
        tasks, rows, recurrences, quota, unattributed = [], [], [], [], []
        details = [self.detail(r["task_id"]) for r in self.memory.all()]
        reviewed_recurrences = {}
        for detail in details:
            for e in detail["events"]:
                p = e["payload"]
                if e["kind"] == "quality" and p["dimension"] == "recurrence" and p["related_run_id"] is not None:
                    reviewed_recurrences[(e["task_id"], e["run_id"], p["related_task_id"], p["related_run_id"])] = e
        for detail in details:
            for row in detail["runs"]:
                row["later_recurrences"] = [e for e in reviewed_recurrences.values() if e["payload"]["value"] == "observed"
                                            and e["payload"]["relation"] == "same_cause"
                                            and e["payload"]["related_task_id"] == row["task_id"]
                                            and e["payload"]["related_run_id"] == row["run_id"]]
        for detail in details:
            if detail["task_id"] == exclude_task:
                continue
            selected = []
            for row in detail["runs"]:
                day = stamp(row["started_at"]).astimezone(dt.timezone.utc).date()
                if (lower and day < lower) or (upper and day > upper):
                    continue
                if category is not None and row["category"] != category or complexity is not None and row["complexity"] != complexity:
                    continue
                selected.append(row)
            if selected:
                tasks.append({**{k: detail[k] for k in ("task_id", "revision", "path")},
                              "sha256": digest(self.memory.local(detail["path"]).read_bytes())})
                rows.extend(selected)
            elif not detail["runs"]:
                day = dt.date.fromisoformat(detail["occurred_on"])
                if not (lower and day < lower or upper and day > upper
                        or category is not None and detail["profile"]["category"] != category
                        or complexity is not None and detail["profile"]["complexity"] != complexity):
                    unattributed.append({k: detail[k] for k in ("task_id", "status", "path", "recorded_attempts", "checks", "related")})
            for e in detail["events"]:
                day = stamp(e["occurred_at"]).astimezone(dt.timezone.utc).date()
                if (lower and day < lower) or (upper and day > upper):
                    continue
                if category is not None and detail["profile"]["category"] != category or complexity is not None and detail["profile"]["complexity"] != complexity:
                    continue
                if e["kind"] == "quality" and e["payload"]["dimension"] == "recurrence":
                    recurrences.append(e)
                elif e["kind"] == "quota_snapshot":
                    quota.append(e)
        groups = {}
        for row in rows:
            key = (row["model"], row["reasoning_effort"], row["category"], row["complexity"], row["execution_mode"])
            groups.setdefault(key, []).append(row)
        dependency_ids = {e["task_id"] for row in rows for e in row["later_recurrences"]}
        dependencies = [{**{k: d[k] for k in ("task_id", "revision", "path")},
                         "sha256": digest(self.memory.local(d["path"]).read_bytes())}
                        for d in details if d["task_id"] in dependency_ids]
        return {"schema_version": 1, "kind": "development-analytics.report", "generated_at": now(),
                "filters": {"since": since, "until": until, "category": category, "complexity": complexity},
                "summary": self.aggregate(rows), "tasks": tasks, "dependencies": dependencies, "tasks_without_runs": unattributed,
                "groups": [{**dict(zip(("model", "reasoning_effort", "category", "complexity", "execution_mode"), key)),
                            **self.aggregate(value)} for key, value in sorted(groups.items(), key=lambda pair: str(pair[0]))],
                "recurrence_reviews": recurrences, "account_quota_snapshots": quota,
                "warnings": ["Execution outcome is not test success, user confirmation or long-term stability.",
                             "Observational samples have task-selection bias; Wilson intervals assume independent runs, repeated attempts violate this assumption.",
                             "Missing metrics remain null; account quota differences are not task costs; API currency is separate.",
                             "No ranking or automatic policy mutation; compare category, complexity and execution mode before reviewing suggestions.",
                             "Periods use run start date UTC; quality follow-ups are current knowledge even for historical cohorts."]}

    def feedback(self, category, complexity, exclude_task=None):
        report = self.report(category=category, complexity=complexity, exclude_task=exclude_task) if category is not None and complexity not in {None, "unknown"} else {"groups": [], "tasks": []}
        signals = []
        for g in report["groups"]:
            if g["tasks"] >= 10 and not g["stale_evidence_runs"] and g["model"] is not None and g["reasoning_effort"] is not None:
                if g["outcomes"]["failed"] >= 3 or g["regressions"] >= 2 or g["fix_recurrences"] >= 2:
                    signals.append({"model": g["model"], "reasoning_effort": g["reasoning_effort"], "action": "review_failures", "basis": g})
                elif g["confirmed_stable_tasks"] >= 10 and not g["regressions"] and not g["fix_recurrences"]:
                    signals.append({"model": g["model"], "reasoning_effort": g["reasoning_effort"], "action": "review_economy_candidate", "basis": g})
        refs = list({r["task_id"]: r for r in report["tasks"] + report.get("dependencies", [])}.values())
        return {"schema_version": 1, "kind": "development-analytics.feedback", "category": category,
                "complexity": complexity, "signals": signals, "tasks": refs,
                "source_sha256": digest(encoded(refs)), "automatic_policy_change": False,
                "systemic_review": any(s["action"] == "review_failures" for s in signals),
                "warning": "Advisory only; minimum 10 distinct tasks per stratum is not proof of model causality or cheaper Codex usage."}


def quality_payload(dimension, value, basis, *, check_id=None, related_task_id=None, related_run_id=None, relation=None, observation_days=None):
    return dict(dimension=dimension, value=value, basis=basis, check_id=check_id,
                related_task_id=related_task_id, related_run_id=related_run_id, relation=relation, observation_days=observation_days)


def quota_payload(data):
    """Allowlist a documented account/rateLimits/read or Desktop tool response.

    Never copy account IDs, balances, reset credits, auth, messages or arbitrary fields.
    """
    buckets = data.get("rateLimitsByLimitId")
    if buckets is None:
        legacy = data.get("rateLimits")
        buckets = {legacy.get("limitId") or "codex": legacy} if isinstance(legacy, dict) else {}
    require(isinstance(buckets, dict), "Invalid account quota response")
    windows = []
    for key, bucket in sorted(buckets.items()):
        require(isinstance(bucket, dict), "Invalid quota bucket")
        for name in ("primary", "secondary"):
            value = bucket.get(name)
            if value is not None:
                require(isinstance(value, dict), "Invalid quota window")
                windows.append({"limit_id": key, "window_minutes": value.get("windowDurationMins"),
                                "used_percent": value.get("usedPercent"), "resets_at": value.get("resetsAt")})
    return {"windows": windows}


def compact_report(report):
    """Small on-demand view; detailed immutable task history remains in PM."""
    return {**{key: report[key] for key in ("schema_version", "kind", "generated_at", "filters", "summary", "groups", "warnings")},
            "tasks_without_runs": len(report["tasks_without_runs"]),
            "recurrence_reviews": len(report["recurrence_reviews"]),
            "account_quota_snapshots": len(report["account_quota_snapshots"])}


def run_check(analytics, task_id, run_id, check_id, command, evidence):
    require(command, "Provide an explicit command after --")
    record = analytics.memory.latest(task_id)
    old = [e for e in extension(record)["events"] if e["kind"] == "quality" and e["run_id"] == run_id
           and e["payload"]["dimension"] == "tests" and e["payload"]["check_id"] == check_id]
    if old:
        return {"event": old[-1], "executed": False, "warning": "Check ID already recorded; interrupted checks need a new ID"}
    fingerprint = digest(encoded(command))
    first = event(record, "quality", quality_payload("tests", "running", f"Explicit local check started; command SHA256 {fingerprint}", check_id=check_id),
                  run_id=run_id, origin="measured", source="development_analytics.run-check", evidence=evidence)
    record = analytics.record(task_id, first, record["revision"])
    started = time.monotonic()
    try:
        result = subprocess.run(command, cwd=analytics.memory.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        outcome, code = ("passed" if result.returncode == 0 else "failed"), result.returncode
    except (OSError, KeyboardInterrupt):
        outcome, code = "interrupted", None
    elapsed = time.monotonic() - started
    # A concurrent PM save is safe: reread context; never rerun the subprocess.
    record = analytics.memory.latest(task_id)
    last = event(record, "quality", quality_payload("tests", outcome, f"Exit code {code}; check wall seconds {elapsed:.6f}; command SHA256 {fingerprint}; output intentionally not retained", check_id=check_id),
                 run_id=run_id, origin="measured", source="development_analytics.run-check", evidence=evidence)
    analytics.record(task_id, last, record["revision"])
    return {"event": last, "executed": True, "returncode": code, "check_duration_seconds": elapsed}


def main(argv=None):
    import json
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("record", "migrate"):
        cmd = sub.add_parser(name)
        cmd.add_argument("task_id")
        cmd.add_argument("--expected-revision", type=int, required=True)
        if name == "record":
            cmd.add_argument("--file", type=Path, required=True)
    detail = sub.add_parser("show")
    detail.add_argument("task_id")
    report = sub.add_parser("report")
    report.add_argument("--since")
    report.add_argument("--until")
    report.add_argument("--category")
    report.add_argument("--complexity")
    report.add_argument("--compact", action="store_true")
    sub.add_parser("validate")
    check = sub.add_parser("run-check")
    check.add_argument("task_id")
    check.add_argument("--run-id", required=True)
    check.add_argument("--check-id", required=True)
    check.add_argument("--evidence", action="append", required=True)
    check.add_argument("check_command", nargs="*")
    args, extra = parser.parse_known_args(argv)
    try:
        a = Analytics(Memory(args.root))
        require(args.command == "run-check" or not extra, "Unexpected arguments")
        if args.command == "record":
            r = a.record(args.task_id, read_json(args.file), args.expected_revision)
            result = {"task_id": r["task_id"], "revision": r["revision"], "path": a.memory.ref(r)}
        elif args.command == "migrate":
            r = a.migrate(args.task_id, args.expected_revision)
            result = {"task_id": r["task_id"], "revision": r["revision"], "path": a.memory.ref(r)}
        elif args.command == "show":
            result = a.detail(args.task_id)
        elif args.command == "report":
            result = a.report(since=args.since, until=args.until, category=args.category, complexity=args.complexity)
            if args.compact:
                result = compact_report(result)
        elif args.command == "run-check":
            command = args.check_command + extra
            if command and command[0] == "--":
                command = command[1:]
            result = run_check(a, args.task_id, args.run_id, args.check_id, command, args.evidence)
        else:
            result = a.memory.validate()
            if not result["errors"]:
                for r in a.memory.all():
                    a.detail(r["task_id"])
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if result.get("errors") or args.command == "run-check" and result["event"]["payload"]["value"] != "passed" else 0
    except (MemoryError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
