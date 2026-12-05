"""Offline routing policy over Project Memory; never calls models or bot runtime.

The Codex agent supplies a reasoned assessment after inspecting selected files.
This tool validates it, consults bounded history and records decisions using the
existing Memory writer. Policy preferences are not measured model costs/quality.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import uuid

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.project_memory import Memory, MemoryError, ROOT, digest, encoded, now, read_json

NAMESPACE = "model_router.v1"
PROFILES = ("focused", "investigation", "architecture", "deep", "exceptional")
LEVELS = {"unknown", "low", "medium", "high"}
FAILURES = {"unknown", "information", "reproduction", "task_definition", "external", "capability"}
TERMINAL = {"succeeded", "failed", "interrupted", "blocked"}
RUN_FIELDS = {"run_id", "decision_id", "model", "reasoning_effort", "model_source", "switch_occurred",
              "switch_reason", "escalation_reason", "started_at", "finished_at", "outcome", "failure_category",
              "failure_basis", "metrics", "metric_sources", "evidence"}
DECISION_FIELDS = {"schema_version", "decision_id", "task_id", "task_revision", "created_at", "catalog_sha256",
                   "client_sha256", "source_sha256", "analysis", "history", "profile", "recommended", "current",
                   "action", "pause_before_changes", "reasons", "warnings", "systemic_review", "automatic_switch", "metrics"}


def require(condition, message):
    if not condition:
        raise MemoryError(message)


def text_value(value):
    return isinstance(value, str) and bool(value.strip())


def strings(value):
    return isinstance(value, list) and all(text_value(x) for x in value)


def identity(value):
    require(isinstance(value, str) and str(uuid.UUID(value)) == value, "Expected canonical UUID")


def timestamp(value):
    require(isinstance(value, str) and dt.datetime.fromisoformat(value).tzinfo is not None,
            "Expected timestamp with timezone")
    return dt.datetime.fromisoformat(value)


def extension(record):
    result = copy.deepcopy(record["extensions"].get(NAMESPACE, {"schema_version": 1, "decisions": [], "runs": []}))
    require(isinstance(result, dict) and set(result) == {"schema_version", "decisions", "runs"}
            and type(result["schema_version"]) is int and result["schema_version"] == 1
            and isinstance(result["decisions"], list) and isinstance(result["runs"], list),
            "Unsupported Router extension; do not overwrite it")
    return result


def validate_history(memory, record):
    """PM's generic writer must preserve Router history too, without routing.

    This guard has no catalog dependency or recursive reads of related tasks.
    Full decision/reference validation remains available in Router.validate.
    """
    require(not any(k.startswith("model_router.") and k != NAMESPACE for k in record["extensions"]),
            "Unsupported Router namespace")
    path = memory.task_dir(record["task_id"]) / f"{record['revision'] - 1:06d}.json"
    previous = read_json(path) if record["revision"] > 1 and path.is_file() else None
    if NAMESPACE not in record["extensions"]:
        require(not previous or NAMESPACE not in previous["extensions"], "Cannot remove Router history")
        return
    ext = extension(record)
    for decision in ext["decisions"]:
        version = decision.get("schema_version") if isinstance(decision, dict) else None
        fields = DECISION_FIELDS | {"analytics_feedback"} if version == 2 else DECISION_FIELDS
        require(isinstance(decision, dict) and set(decision) == fields and type(version) is int
                and version in {1, 2}, "Invalid saved decision")
    if previous and NAMESPACE in previous["extensions"]:
        old = extension(previous)
        require(ext["decisions"][:len(old["decisions"])] == old["decisions"],
                "Router decisions are append-only")
        runs = {r["run_id"]: r for r in ext["runs"]}
        for run in old["runs"]:
            current = runs.get(run["run_id"])
            require(current is not None, "Cannot remove Router runs")
            if run["outcome"] in TERMINAL:
                require(current == run, "Terminal run is immutable; create another run")
            else:
                require(all(current[k] == run[k] for k in ("decision_id", "started_at", "model", "reasoning_effort", "model_source")),
                        "Run identity/model changed; use a new run_id")


class Router:
    def __init__(self, memory, catalog, client):
        self.memory, self.catalog, self.client = memory, copy.deepcopy(catalog), copy.deepcopy(client)
        require(type(catalog.get("schema_version")) is int and catalog["schema_version"] == 1 and catalog.get("profiles") == list(PROFILES), "Unsupported catalog")
        require(type(client.get("schema_version")) is int and client["schema_version"] == 1, "Unsupported client snapshot")
        require(isinstance(catalog.get("models"), list) and catalog["models"], "Empty model catalog")
        self.configs = {}
        pairs = set()
        for item in catalog["models"]:
            require(isinstance(item, dict) and all(text_value(item.get(k)) for k in ("id", "model", "label", "reasoning_effort", "facts")), "Invalid model entry")
            require(item["id"] not in self.configs and (item["model"], item["reasoning_effort"]) not in pairs, "Duplicate configuration")
            require(type(item.get("enabled")) is bool and type(item.get("exceptional")) is bool
                    and type(item.get("preference")) is int and item["preference"] >= 0, "Invalid model policy")
            require(strings(item.get("profiles")) and item["profiles"] and set(item["profiles"]) <= set(PROFILES), "Invalid model profiles")
            require(strings(item.get("sources")) and item["sources"] and strings(item.get("limitations")), "Model facts require sources/limitations")
            self.configs[item["id"]] = item
            pairs.add((item["model"], item["reasoning_effort"]))
        for field in ("manual_switch_same_chat", "context_preserved_on_switch", "automatic_switch_current_chat",
                      "subagents", "mixed_model_subagents", "subagent_reasoning", "worktrees"):
            require(client.get(field) is None or type(client.get(field)) is bool, "Invalid client capability")
        available = client.get("available_configs")
        require(available is None or (strings(available) and set(available) <= set(self.configs)), "Invalid availability snapshot")

    def validate_analysis(self, analysis, record, check_sources=True):
        fields = {"goal", "basis", "complexity", "risk", "uncertainty", "regression_risk", "architecture",
                  "cross_component", "files", "components", "history_query", "history_review", "failure"}
        require(isinstance(analysis, dict) and set(analysis) == fields, "Invalid analysis fields; see example.json")
        require(all(text_value(analysis[k]) for k in ("goal", "basis", "history_query")), "Analysis needs goal, basis and history query")
        require(all(analysis[k] in LEVELS for k in ("complexity", "risk", "uncertainty", "regression_risk")), "Invalid assessment level")
        require(all(type(analysis[k]) is bool for k in ("architecture", "cross_component")), "Invalid architecture flags")
        require(strings(analysis["files"]) and strings(analysis["components"]), "Invalid files/components")
        for name in analysis["files"]:
            path = self.memory.local(name)
            require(not check_sources or path.is_file(), f"Inspect an existing source file: {name}")
        review = analysis["history_review"]
        require(isinstance(review, list) and len(review) <= 5, "Review at most five historical tasks")
        ids = set()
        for item in review:
            require(isinstance(item, dict) and set(item) == {"task_id", "relation", "basis"}
                    and item["relation"] in {"same_cause", "related", "symptom_only"} and text_value(item["basis"]), "Invalid history review")
            require(item["task_id"] not in ids and item["task_id"] != record["task_id"], "Duplicate/self history review")
            self.memory.latest(item["task_id"])
            ids.add(item["task_id"])
        failure = analysis["failure"]
        require(isinstance(failure, dict) and set(failure) == {"category", "basis", "evidence"}
                and failure["category"] in FAILURES and text_value(failure["basis"]), "Diagnose failures before escalating")
        evidence = {e["id"] for e in record["evidence"]}
        require(strings(failure["evidence"]) and set(failure["evidence"]) <= evidence, "Unknown failure evidence")
        if failure["category"] == "capability":
            require(failure["evidence"], "Capability failure needs evidence")

    def history(self, analysis, record):
        warnings = []
        try:
            matches = self.memory.search(analysis["history_query"], 5)
        except (MemoryError, OSError, sqlite3.Error) as exc:
            # FTS may be absent; explicit reviewed IDs still work. Never silently
            # interpret a failed search as evidence that no problem existed.
            matches = []
            warnings.append(f"History search unavailable ({type(exc).__name__}); use explicit IDs or rg")
        selected = {x["task_id"]: x for x in analysis["history_review"]}
        found_ids = [x["id"] for x in matches if x["kind"] == "task" and x["id"] != record["task_id"]]
        ids = list(dict.fromkeys([*selected, *found_ids]))[:5]
        result = []
        for task_id in ids:
            task = self.memory.latest(task_id)
            self.validate_extension(task)
            ext = extension(task)
            result.append({"task_id": task_id, "revision": task["revision"], "path": self.memory.ref(task),
                           "review": selected.get(task_id), "freshness": self.memory.freshness(task),
                           "status": task["status"], "root_cause": task["root_cause"],
                           "failed_attempts": sum(a["outcome"] == "failed" for a in task["attempts"]),
                           "runs": [{k: r.get(k) for k in ("run_id", "task_revision", "model", "reasoning_effort", "outcome", "failure_category", "evidence")}
                                    for r in ext["runs"][-5:]]})
        return result, warnings

    def current_config(self, current):
        require(isinstance(current, dict) and set(current) == {"model", "reasoning_effort", "source"}, "Invalid current configuration")
        require(all(current[k] is None or text_value(current[k]) for k in current), "Invalid current metadata")
        if current["model"] is not None or current["reasoning_effort"] is not None:
            require(text_value(current["source"]), "Observed configuration needs a source; defaults are not current state")
        return next((c for c in self.configs.values() if c["model"] == current["model"]
                     and c["reasoning_effort"] == current["reasoning_effort"]), None)

    def assess(self, task_id, analysis, current=None):
        record = self.memory.latest(task_id)
        self.validate_extension(record)
        require(record["status"] not in {"completed", "cancelled"}, "Route active/planned/blocked tasks; create a new task for new work")
        self.validate_analysis(analysis, record)
        current = current or {"model": None, "reasoning_effort": None, "source": None}
        active = self.current_config(current)
        history, warnings = self.history(analysis, record)
        from tools.development_analytics import Analytics
        category = analysis["components"][0] if analysis["components"] else None
        feedback = Analytics(self.memory).feedback(category, analysis["complexity"], exclude_task=task_id)
        for signal in feedback["signals"]:
            warnings.append(f"Analytics advisory: {signal['action']} for {signal['model']} / {signal['reasoning_effort']}; review evidence and task-selection bias before changing policy")
        reasons = [analysis["basis"]]
        profile = "focused"
        if any(analysis[k] in {"medium", "high", "unknown"} for k in ("complexity", "uncertainty", "risk", "regression_risk")):
            profile = "investigation"
        if analysis["architecture"] or analysis["cross_component"] or analysis["complexity"] == "high":
            profile = "architecture"
        if analysis["risk"] == "high" or analysis["regression_risk"] == "high":
            profile = "deep"
        relevant = [h for h in history if h["review"] and h["review"]["relation"] != "symptom_only"]
        repeated = sum(h["failed_attempts"] for h in relevant) + sum(a["outcome"] == "failed" for a in record["attempts"]) >= 2
        observed_failures, observed_successes = [], []
        own_runs = {"task_id": task_id, "review": {"relation": "same_cause"},
                    "freshness": self.memory.freshness(record), "runs": extension(record)["runs"]}
        for h in [*relevant, own_runs]:
            # Reviewed history is a lead; stale or merely related evidence is not
            # an experiment establishing this model's ability on the new task.
            if h["review"]["relation"] != "same_cause" or h["freshness"]["evidence"]:
                continue
            for run in h["runs"]:
                # Latest evidence can be deliberately refreshed after code changes.
                # A past run still cites the hashes in its original PM context.
                context = read_json(self.memory.task_dir(h["task_id"]) / f"{run['task_revision']:06d}.json")
                cited = {**context, "evidence": [e for e in context["evidence"] if e["id"] in run["evidence"]]}
                if self.memory.freshness(cited)["evidence"]:
                    warnings.append("Original run evidence changed: recheck before drawing capability conclusions")
                    continue
                config = next((c for c in self.configs.values() if c["model"] == run.get("model")
                               and c["reasoning_effort"] == run.get("reasoning_effort")), None)
                if config and run.get("evidence") and run.get("outcome") in {"failed", "succeeded"}:
                    pair = (config, h["task_id"], run["run_id"])
                    if run["outcome"] == "succeeded":
                        observed_successes.append(pair)
                    elif run.get("failure_category") == "capability":
                        observed_failures.append(pair)
        if repeated:
            reasons.append("Reviewed history contains repeated failures: investigate a systemic cause; similar symptoms do not establish it")
            if profile == "focused":
                profile = "investigation"
        weak_failures = [x for x in observed_failures if "architecture" not in x[0]["profiles"]]
        if len({x[2] for x in weak_failures}) >= 2:
            profile = "deep"
            reasons.append("At least two reviewed, evidenced capability failures on a weaker configuration justify root-cause work")
        failure = analysis["failure"]
        strong_failure = any("deep" in x[0]["profiles"] for x in observed_failures)
        if failure["category"] == "capability" and strong_failure and not self.memory.freshness(record)["evidence"]:
            profile = "exceptional"
            reasons.append("Evidenced capability diagnosis after a reviewed deep-profile failure; exceptional configuration may be considered")
        candidates = [c for c in self.configs.values() if c["enabled"] and profile in c["profiles"]
                      and (not c["exceptional"] or profile == "exceptional")]
        available = self.client.get("available_configs")
        if available is not None:
            candidates = [c for c in candidates if c["id"] in available]
        failed_ids = {x[0]["id"] for x in observed_failures}
        succeeded_ids = {x[0]["id"] for x in observed_successes}
        # A witnessed capability failure excludes a configuration until a later
        # agent review changes the diagnosis. Success is a tie-break, not a score.
        candidates = [c for c in candidates if c["id"] not in failed_ids]
        candidates.sort(key=lambda c: (c["preference"], c["id"] not in succeeded_ids, c["id"]))
        chosen = candidates[0] if candidates else None
        risky = analysis["risk"] in {"high", "unknown"} or analysis["regression_risk"] in {"high", "unknown"} or analysis["architecture"] or analysis["cross_component"]
        pause, action = False, "continue"
        if failure["category"] in {"information", "reproduction", "task_definition", "external"}:
            action, pause = "resolve_failure_cause", True
            reasons.append("Resolve missing information/reproduction/task definition/external constraint before model escalation")
        elif active and profile in active["profiles"] and active["id"] not in failed_ids:
            action = "continue_current"
            reasons.append("Current configuration meets the requirement; avoid reloading context solely to downshift")
        elif chosen is None:
            action, pause = "review_catalog_or_availability", True
            reasons.append("No enabled and advertised configuration meets the requirement; do not silently downgrade")
        elif active:
            action, pause = ("pause_for_switch", True) if risky else ("continue_with_checks", False)
            reasons.append("Current configuration does not meet this policy profile; risky edits require user-controlled switching")
        else:
            action, pause = ("verify_current_before_changes", True) if risky else ("continue_current_unknown", False)
            reasons.append("Current model or effort is unknown/unmapped; never infer it from defaults or chat title")
        if available is None:
            warnings.append("Model availability unknown: verify in the active client before switching/delegating")
        changes = [change for h in history for change in h["freshness"]["evidence"]]
        if any(change.get("snapshot") == "verified" for change in changes):
            warnings.append("Working evidence changed or disappeared; verified snapshots preserve the historical observations")
        if any(change.get("snapshot") != "verified" for change in changes):
            warnings.append("Historical evidence changed, disappeared or is damaged; recheck it before drawing capability conclusions")
        return {"schema_version": 2, "decision_id": str(uuid.uuid4()), "task_id": task_id,
                "task_revision": record["revision"], "created_at": now(),
                "catalog_sha256": digest(encoded(self.catalog)), "client_sha256": digest(encoded(self.client)),
                "source_sha256": {name: digest(self.memory.local(name).read_bytes()) for name in analysis["files"]},
                "analysis": copy.deepcopy(analysis), "history": history,
                "profile": profile, "recommended": self.brief(chosen), "current": copy.deepcopy(current),
                "action": action, "pause_before_changes": pause, "reasons": reasons, "warnings": warnings,
                "systemic_review": repeated or bool(weak_failures) or feedback["systemic_review"],
                "analytics_feedback": feedback,
                "automatic_switch": False, "metrics": {"tokens": None, "cost": None, "weekly_quota_percent": None}}

    @staticmethod
    def brief(config):
        return {k: config[k] for k in ("id", "model", "reasoning_effort", "label")} if config else None

    def save_decision(self, decision, expected_revision):
        record = self.memory.latest(decision["task_id"])
        require(record["revision"] == expected_revision == decision["task_revision"], "Revision conflict: reassess current code/memory")
        require(all(digest(self.memory.local(name).read_bytes()) == sha for name, sha in decision["source_sha256"].items()),
                "Inspected source changed: reassess before saving")
        ext = extension(record)
        ext["decisions"].append(copy.deepcopy(decision))
        record["extensions"][NAMESPACE] = ext
        record["assessment"] = {"complexity": decision["analysis"]["complexity"], "risk": decision["analysis"]["risk"], "basis": decision["analysis"]["basis"]}
        if record["status"] == "planned":
            record["status"] = "active"
        return self.memory.save(record, expected_revision)

    def record_run(self, task_id, data, expected_revision):
        record = self.memory.latest(task_id)
        require(record["revision"] == expected_revision, "Revision conflict: read latest task before recording")
        self.validate_extension(record)
        ext = extension(record)
        decision = self.validate_run_data(data, record, ext)
        previous = next((r for r in ext["runs"] if r["run_id"] == data["run_id"]), None)
        if previous:
            if all(previous[k] == data[k] for k in RUN_FIELDS):
                return record  # Lost acknowledgement: no duplicate revision/event.
            require(previous["outcome"] not in TERMINAL, "Terminal run is immutable; create another run for a new attempt")
            require(all(previous[k] == data[k] for k in ("decision_id", "started_at", "model", "reasoning_effort", "model_source")), "Run identity/model changed; use a new run_id")
        run = {**copy.deepcopy(data), "schema_version": 1, "kind": "development.run", "task_id": task_id,
               "task_revision": record["revision"], "recorded_at": now(),
               "recommended": decision["recommended"], "memory_path": self.memory.ref(record)}
        ext["runs"] = [r for r in ext["runs"] if r["run_id"] != run["run_id"]] + [run]
        record["extensions"][NAMESPACE] = ext
        from tools.development_analytics import append_snapshot
        append_snapshot(record, run, record["revision"] + 1)
        return self.memory.save(record, expected_revision)

    def validate_run_data(self, data, record, ext):
        require(isinstance(data, dict) and set(data) == RUN_FIELDS, "Invalid run fields; see run-example.json")
        identity(data["run_id"])
        identity(data["decision_id"])
        decision = next((d for d in ext["decisions"] if d["decision_id"] == data["decision_id"]), None)
        require(decision is not None, "Run must reference a decision from this task")
        for key in ("model", "reasoning_effort", "model_source", "switch_reason", "escalation_reason"):
            require(data[key] is None or text_value(data[key]), f"Invalid run {key}")
        if data["model"] or data["reasoning_effort"]:
            require(text_value(data["model_source"]), "Actual model needs an observed/user-supplied source")
        require(data["switch_occurred"] is None or type(data["switch_occurred"]) is bool, "Invalid switching fact")
        require(data["switch_occurred"] is not True or text_value(data["switch_reason"]), "Explain observed switch")
        start = timestamp(data["started_at"])
        require(data["outcome"] in TERMINAL | {"unknown", "running"}, "Invalid outcome")
        finish = timestamp(data["finished_at"]) if data["finished_at"] is not None else None
        require(finish is None or finish >= start, "Run finishes before it starts")
        require(data["outcome"] not in TERMINAL or finish is not None, "Terminal outcome needs finish time")
        require(data["outcome"] != "running" or finish is None, "Running run cannot have finish time")
        require(data["failure_category"] in FAILURES and text_value(data["failure_basis"]), "Record failure diagnosis (unknown is valid)")
        require(strings(data["evidence"]) and set(data["evidence"]) <= {e["id"] for e in record["evidence"]}, "Unknown run evidence")
        if data["outcome"] in {"succeeded", "failed"}:
            require(data["evidence"], "Observed result needs evidence; a recommendation is not a completed task")
        for field in ("metrics", "metric_sources"):
            require(isinstance(data[field], dict) and set(data[field]) == {"tokens", "duration_seconds", "cost"}, "Invalid metrics")
        for key, value in data["metrics"].items():
            require(value is None or (type(value) in {int, float} and math.isfinite(value) and value >= 0), "Invalid measured metric")
            require(value is None or text_value(data["metric_sources"][key]), "Measured values require a source; otherwise use null")
            require(data["metric_sources"][key] is None or text_value(data["metric_sources"][key]), "Invalid metric source")
        require(data["metrics"]["tokens"] is None or type(data["metrics"]["tokens"]) is int, "Tokens must be an integer or null")
        return decision

    def validate_extension(self, record):
        """Validate references against their original PM revision, not new evidence."""
        ext = extension(record)
        ids, run_ids = set(), set()
        for decision in ext["decisions"]:
            version = decision.get("schema_version") if isinstance(decision, dict) else None
            fields = DECISION_FIELDS | {"analytics_feedback"} if version == 2 else DECISION_FIELDS
            require(isinstance(decision, dict) and set(decision) == fields and type(version) is int
                    and version in {1, 2} and decision.get("task_id") == record["task_id"], "Invalid saved decision")
            if version == 2:
                from tools.development_analytics import validate_feedback
                validate_feedback(self.memory, decision["analytics_feedback"])
            identity(decision["decision_id"])
            require(decision["decision_id"] not in ids, "Duplicate decision ID")
            ids.add(decision["decision_id"])
            timestamp(decision["created_at"])
            revision = decision["task_revision"]
            require(type(revision) is int and 1 <= revision < record["revision"], "Invalid decision context revision")
            source_record = read_json(self.memory.task_dir(record["task_id"]) / f"{revision:06d}.json")
            self.validate_analysis(decision["analysis"], source_record, check_sources=False)
            self.current_config(decision["current"])
            require(decision["profile"] in PROFILES and type(decision["pause_before_changes"]) is bool
                    and decision["automatic_switch"] is False and type(decision["systemic_review"]) is bool
                    and decision["action"] in {"continue", "resolve_failure_cause", "review_catalog_or_availability", "continue_current",
                                               "pause_for_switch", "continue_with_checks", "verify_current_before_changes", "continue_current_unknown"}, "Invalid saved disposition")
            require(decision["metrics"] == {"tokens": None, "cost": None, "weekly_quota_percent": None}, "Decision must not invent metrics")
            require(isinstance(decision["history"], list) and len(decision["history"]) <= 5, "Invalid bounded history")
            for history in decision["history"]:
                require(isinstance(history, dict) and type(history.get("revision")) is int and history["revision"] >= 1, "Invalid history reference")
                path = self.memory.task_dir(history["task_id"]) / f"{history['revision']:06d}.json"
                require(path.is_file() and history["path"] == path.relative_to(self.memory.root).as_posix(), "Missing/invalid history reference")
            require(strings(decision["reasons"]) and strings(decision["warnings"]), "Invalid saved rationale")
            for value in [decision["catalog_sha256"], decision["client_sha256"], *decision["source_sha256"].values()]:
                require(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value), "Invalid decision fingerprint")
            require(set(decision["source_sha256"]) == set(decision["analysis"]["files"]), "Invalid inspected file set")
            recommended = decision["recommended"]
            require(recommended is None or (isinstance(recommended, dict) and set(recommended) == {"id", "model", "reasoning_effort", "label"}
                    and all(text_value(x) for x in recommended.values())), "Invalid saved recommendation")
        for run in ext["runs"]:
            extra = {"schema_version", "kind", "task_id", "task_revision", "recorded_at", "recommended", "memory_path"}
            require(isinstance(run, dict) and set(run) == RUN_FIELDS | extra and type(run["schema_version"]) is int
                    and run["schema_version"] == 1 and run["kind"] == "development.run" and run["task_id"] == record["task_id"], "Invalid saved run")
            require(run["run_id"] not in run_ids, "Duplicate run ID")
            run_ids.add(run["run_id"])
            revision = run["task_revision"]
            require(type(revision) is int and 1 <= revision < record["revision"], "Invalid run context revision")
            source_record = read_json(self.memory.task_dir(record["task_id"]) / f"{revision:06d}.json")
            decision = self.validate_run_data({k: run[k] for k in RUN_FIELDS}, source_record, ext)
            require(run["memory_path"] == self.memory.ref(source_record) and run["recommended"] == decision["recommended"]
                    and decision["task_revision"] <= revision, "Invalid run context link")
            timestamp(run["recorded_at"])

    def handoff(self, task_id, expected_revision, summary, steps, new_chat=False):
        require(text_value(summary) and strings(steps) and steps, "Handoff needs summary and concrete next steps")
        record = self.memory.latest(task_id)
        require(record["revision"] == expected_revision, "Revision conflict: read latest task")
        record["checkpoint"] = {"summary": summary, "next_steps": steps, "questions": record["checkpoint"]["questions"]}
        saved = self.memory.save(record, expected_revision)
        decisions = extension(saved)["decisions"]
        recommendation = decisions[-1]["recommended"] if decisions else None
        prompt = (f"Продолжи задачу {task_id}, Project Memory revision {saved['revision']}: {self.memory.ref(saved)}.\n"
                  "Прочитай AGENTS.md, проверь git status --short, выполни Project Memory validate, "
                  f"show {task_id} и context по теме. Проверь свежесть evidence и актуальный код; старые проверки исторические.\n"
                  f"Checkpoint: {summary}\nСледующие шаги: " + "; ".join(steps) + ".\n"
                  f"Рекомендация: {json.dumps(recommendation, ensure_ascii=False)}. Подтверди текущую модель/effort, "
                  "переоцени рекомендацию при изменении условий. Не коммить без разрешения.\n"
                  + ("Это новый чат; восстанови контекст из этой памяти и проверь наличие незакоммиченных исходников."
                     if new_chat else "Продолжай в текущем чате после ручного переключения; новый чат не требуется."))
        return {"task_id": task_id, "revision": saved["revision"], "path": self.memory.ref(saved),
                "prompt": prompt, "new_chat_required": False, "context_preserved": self.client.get("context_preserved_on_switch")}

    def parallel(self, plan):
        require(isinstance(plan, dict) and set(plan) == {"authorized", "benefit", "tasks"}, "Invalid parallel plan")
        require(type(plan["authorized"]) is bool and text_value(plan["benefit"]), "Need user authorization and coordination benefit")
        tasks = plan["tasks"]
        require(isinstance(tasks, list) and 2 <= len(tasks) <= 3, "Use two or three independent subtasks")
        reasons = []
        if not plan["authorized"]:
            reasons.append("User authorization required; do not launch independent sessions")
        if self.client.get("subagents") is not True:
            reasons.append("Subagents unsupported or unknown; execute sequentially")
        if self.client.get("worktrees") is not True:
            reasons.append("Worktree support unknown; do not launch parallel writers")
        if self.client.get("subagent_reasoning") is not True:
            reasons.append("Per-agent reasoning unsupported or unknown")
        cap = self.client.get("max_concurrent_agents")
        if type(cap) is not int or len(tasks) + 1 > cap:
            reasons.append("Insufficient/unknown concurrency slots including parent")
        result = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=self.memory.root, capture_output=True, text=True, encoding="utf-8")
        require(result.returncode == 0, "Cannot verify registered Git worktrees")
        worktrees = {Path(line[9:]).resolve() for line in result.stdout.splitlines() if line.startswith("worktree ")}
        ownership, roots, ids, configs, payloads = [], set(), set(), [], []
        for task in tasks:
            require(isinstance(task, dict) and set(task) == {"task_id", "config_id", "worktree", "write_paths"}, "Invalid subtask")
            record = self.memory.latest(task["task_id"])
            require(record["status"] not in {"completed", "cancelled"}, "Subtask already closed")
            require(task["task_id"] not in ids, "Duplicate parallel task")
            ids.add(task["task_id"])
            config = self.configs.get(task["config_id"])
            require(config and config["enabled"], "Disabled/unknown subagent configuration")
            configs.append(config["model"])
            available = self.client.get("available_configs")
            if available is None or config["id"] not in available:
                reasons.append("Subagent model availability unverified")
            require(text_value(task["worktree"]), "Provide an isolated registered worktree")
            root = Path(task["worktree"]).resolve()
            require(root in worktrees and root != self.memory.root and root not in roots, "Each writer needs a distinct registered worktree")
            roots.add(root)
            state = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, encoding="utf-8")
            require(state.returncode == 0 and not state.stdout.strip(), "Parallel worktree must start clean; preserve/review existing changes")
            require(strings(task["write_paths"]) and task["write_paths"], "Subtask needs exclusive write paths")
            for name in task["write_paths"]:
                self.memory.local(name)
                require(not any(c in name for c in "*?[]"), "Use explicit file/directory ownership, not globs")
                path = Path(name).as_posix().rstrip("/").casefold()
                require(path not in {".", ""} and not any(path == shared or path.startswith(shared + "/") or shared.startswith(path + "/")
                        for shared in ("docs/project-memory/tasks", "docs/project-memory/summaries")),
                        "Only coordinator writes shared memory; assign a bounded code scope")
                require((root / name).resolve().is_relative_to(root), "Subtask path escapes its worktree")
                for owner, other in ownership:
                    require(owner == task["task_id"] or not (path == other or path.startswith(other + "/") or other.startswith(path + "/")), "Overlapping write ownership: serialize these tasks")
                ownership.append((task["task_id"], path))
            payloads.append({"model": config["model"], "reasoning_effort": config["reasoning_effort"], "fork_turns": "none",
                             "message": f"Work only in {root}. Read AGENTS.md and Project Memory {task['task_id']}. "
                                        f"Canonical memory (read only): {self.memory.local(self.memory.ref(record))}. "
                                        f"Exclusive write scope: {', '.join(task['write_paths'])}. Verify base contains required code; "
                                        "worktrees do not copy dirty changes. No bot/runtime/data operations or commits. "
                                        "Return files, diff, checks and conclusions to coordinator; coordinator saves shared memory."})
        if len(set(configs)) > 1 and self.client.get("mixed_model_subagents") is not True:
            reasons.append("Different subagent models unsupported or unknown; no imitation")
        return {"allowed": not reasons, "reasons": reasons, "spawn_payloads": payloads if not reasons else [],
                "launched": False, "benefit": plan["benefit"],
                "warning": "Shared account quota; evaluate coordination cost. Parent reviews/integrates diffs sequentially and saves memory. Recheck tools and human authorization before dispatch."}


def probe(session_file=None, thread_id=None, models_cache=None):
    """Read only selected metadata, never return messages, prompts or auth data."""
    result = {"current": {"model": None, "reasoning_effort": None, "source": None}, "advertised_models": [], "warnings": []}
    if session_file:
        require(text_value(thread_id), "Session introspection requires the exact current thread ID")
        identity(thread_id)
        require(thread_id in Path(session_file).name, "Session file is not the requested thread")
        latest = None
        with Path(session_file).open(encoding="utf-8") as stream:
            for line in stream:
                event = json.loads(line)
                if event.get("type") == "turn_context":
                    payload = event.get("payload", {})
                    latest = {"model": payload.get("model"), "reasoning_effort": payload.get("effort", payload.get("reasoning_effort")),
                              "source": "explicit current-thread turn_context metadata"}
        if latest:
            result["current"] = latest
        result["warnings"].append("Metadata describes the latest recorded turn; it is not a live model-switch setter")
    if models_cache:
        cache = read_json(Path(models_cache))
        result["cache_fetched_at"] = cache.get("fetched_at")
        for model in cache.get("models", []):
            result["advertised_models"].append({"model": model.get("slug"), "visibility": model.get("visibility"),
                                                "reasoning_efforts": [e.get("effort") for e in model.get("supported_reasoning_levels", [])]})
        result["warnings"].append("Cached advertisement is not proof of successful model use or current account access")
    return result


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--catalog", type=Path, default=ROOT / "docs/model-router/catalog.json")
    parser.add_argument("--client", type=Path, default=ROOT / "docs/model-router/client.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("catalog")
    sub.add_parser("validate")
    inspect = sub.add_parser("probe")
    inspect.add_argument("--session-file", type=Path)
    inspect.add_argument("--thread-id")
    inspect.add_argument("--models-cache", type=Path)
    route = sub.add_parser("route")
    route.add_argument("task_id")
    route.add_argument("--analysis", type=Path, required=True)
    route.add_argument("--current-model")
    route.add_argument("--current-effort")
    route.add_argument("--current-source")
    route.add_argument("--save", action="store_true")
    route.add_argument("--expected-revision", type=int)
    run = sub.add_parser("record-run")
    run.add_argument("task_id")
    run.add_argument("--file", type=Path, required=True)
    run.add_argument("--expected-revision", type=int, required=True)
    handoff = sub.add_parser("handoff")
    handoff.add_argument("task_id")
    handoff.add_argument("--expected-revision", type=int, required=True)
    handoff.add_argument("--summary", required=True)
    handoff.add_argument("--next", action="append", required=True)
    handoff.add_argument("--new-chat", action="store_true")
    parallel = sub.add_parser("parallel")
    parallel.add_argument("--file", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "probe":
            result = probe(args.session_file, args.thread_id, args.models_cache)
        else:
            router = Router(Memory(args.root), read_json(args.catalog), read_json(args.client))
            if args.command == "catalog":
                result = {"catalog": router.catalog, "client": router.client}
            elif args.command == "validate":
                result = router.memory.validate()
                if not result["errors"]:
                    for record in router.memory.all():
                        for path in router.memory.revisions(record["task_id"]):
                            router.validate_extension(read_json(path))
            elif args.command == "route":
                result = router.assess(args.task_id, read_json(args.analysis), {"model": args.current_model, "reasoning_effort": args.current_effort, "source": args.current_source})
                if args.save:
                    require(args.expected_revision is not None, "--save requires --expected-revision")
                    saved = router.save_decision(result, args.expected_revision)
                    result = {"decision": result, "saved_revision": saved["revision"], "path": router.memory.ref(saved)}
            elif args.command == "record-run":
                saved = router.record_run(args.task_id, read_json(args.file), args.expected_revision)
                result = {"task_id": saved["task_id"], "revision": saved["revision"], "path": router.memory.ref(saved)}
            elif args.command == "handoff":
                result = router.handoff(args.task_id, args.expected_revision, args.summary, args.next, args.new_chat)
            else:
                result = router.parallel(read_json(args.file))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if isinstance(result, dict) and result.get("errors") else 0
    except (MemoryError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
