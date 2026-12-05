"""Offline Project Memory. Canonical JSON revisions in Git; disposable FTS5 index.

Standard library only. Never imports bot runtime, reads .env or opens bot SQLite.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

VERSION = 1
ROOT = Path(__file__).resolve().parents[1]
TASK_ID = re.compile(r"PM-\d{8}-[0-9a-f]{12}\Z")
STATUSES = {"planned", "active", "blocked", "completed", "cancelled"}
STATES = {"confirmed", "hypothesis", "refuted", "superseded"}
CONFIDENCE = {"high", "medium", "low"}
SECRET = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b|\bsk-[A-Za-z0-9_-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:BOT_TOKEN|AI_GATEWAY_TOKEN)\s*[=:]\s*[^\s<]{8,}")
PRIVATE = re.compile(r"(?:https?://(?:t\.me|api\.telegram\.org)/|tg://user\?id=|(?<!\w)@[A-Za-z][A-Za-z0-9_]{4,}\b)")
ALIASES = {
    "identity": ["username", "usernames", "юзернейм", "юзернеймы", "никнейм", "идентификация", "идентичность", "user_id", "sender_chat", "alias", "алиас", "users_items", "user_identity"],
    "storage": ["sqlite", "хранилище", "сохранение", "транзакция", "wal", "snapshot", "commit"],
    "delivery": ["доставка", "уведомление", "retry", "receipt", "outbox", "telegram"],
    "performance": ["задержка", "задержки", "медленно", "производительность", "latency", "профиль", "индекс"],
}


class MemoryError(ValueError):
    pass


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encoded(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def read_json(path: Path):
    # Duplicate keys and merge conflict fragments must not be silently accepted.
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise MemoryError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    def invalid_constant(value):
        raise MemoryError(f"Non-finite JSON number: {value}")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs, parse_constant=invalid_constant)


def atomic_write(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class Memory:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.home = self.root / "docs/project-memory"
        self.tasks = self.home / "tasks"
        self.cache = self.root / ".project-memory"
        from tools.evidence_cas import EvidenceStore
        self.cas = EvidenceStore(self)

    def local(self, name: str) -> Path:
        if not isinstance(name, str) or not name or "\\" in name or ":" in name:
            raise MemoryError("Use repository-relative POSIX paths")
        part = PurePosixPath(name)
        if part.is_absolute() or ".." in part.parts:
            raise MemoryError("Path escapes repository")
        if any(p.startswith(".env") or p in {".git", "runtime_data", "backups", ".project-memory"} for p in part.parts):
            raise MemoryError("Private/runtime paths are not memory sources")
        path = (self.root / name).resolve()
        if not path.is_relative_to(self.root):
            raise MemoryError("Symlink escapes repository")
        return path

    @contextlib.contextmanager
    def lock(self):
        self.cache.mkdir(parents=True, exist_ok=True)
        with (self.cache / "writer.lock").open("a+b") as handle:
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise MemoryError("Another memory writer is active; retry") from exc
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    def task_dir(self, task_id):
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
            raise MemoryError("Invalid task_id")
        return self.local(f"docs/project-memory/tasks/{task_id}")

    def revisions(self, task_id):
        return sorted(self.task_dir(task_id).glob("[0-9][0-9][0-9][0-9][0-9][0-9].json"))

    def latest(self, task_id):
        revisions = self.revisions(task_id)
        if not revisions:
            raise MemoryError(f"Unknown task: {task_id}")
        previous, first = None, None
        for number, path in enumerate(revisions, 1):
            record = read_json(path)
            self.validate_record(record)
            if record["task_id"] != task_id or record["revision"] != number or path.name != f"{number:06d}.json" or record["previous_sha256"] != previous:
                raise MemoryError(f"Broken history: {task_id}")
            if first and any(record[k] != first[k] for k in ("created_at", "origin_key")):
                raise MemoryError(f"Changed immutable metadata: {task_id}")
            first = first or record
            previous = digest(path.read_bytes())
        return record

    def all(self):
        result = []
        for path in sorted(self.tasks.glob("PM-*")):
            if path.is_dir():
                revisions = self.revisions(path.name)
                if revisions:
                    result.append(self.latest(path.name))
        return result

    def ref(self, record):
        return f"docs/project-memory/tasks/{record['task_id']}/{record['revision']:06d}.json"

    def template(self, title, origin_key, occurred_on):
        stamp = now()
        return {
            "schema_version": VERSION, "task_id": f"PM-{occurred_on.replace('-', '')}-{uuid.uuid4().hex[:12]}",
            "revision": 0, "previous_sha256": None, "created_at": stamp, "updated_at": stamp,
            "occurred_on": occurred_on, "origin_key": origin_key, "status": "planned",
            "title": title, "summary": title, "problem": title,
            "root_cause": {"text": "Не установлена", "state": "hypothesis", "confidence": "low", "evidence": []},
            "attempts": [], "solution": "", "limitations": [], "recheck": [], "claims": [],
            "evidence": [], "checks": [], "files": [], "components": [], "tags": [], "related": [],
            "git": {"base_commit": None, "commits": [], "worktree_note": "Не проверено"},
            "checkpoint": {"summary": "Задача создана", "next_steps": [], "questions": []},
            "assessment": {"complexity": "unknown", "risk": "unknown", "basis": "Не оценено"},
            "extensions": {},
        }

    def validate_record(self, record):
        required = set(self.template("", "", "2000-01-01"))
        if not isinstance(record, dict) or set(record) != required:
            raise MemoryError("Missing or unknown fields; extension data belongs in extensions")
        if type(record["schema_version"]) is not int or record["schema_version"] != VERSION:
            raise MemoryError("Unsupported schema_version")
        self.task_dir(record["task_id"])
        if type(record["revision"]) is not int or not 1 <= record["revision"] <= 999999:
            raise MemoryError("Invalid revision")
        if record["previous_sha256"] is not None and not re.fullmatch(r"[a-f0-9]{64}", record["previous_sha256"]):
            raise MemoryError("Invalid previous_sha256")
        dt.date.fromisoformat(record["occurred_on"])
        for field in ("created_at", "updated_at"):
            if dt.datetime.fromisoformat(record[field]).tzinfo is None:
                raise MemoryError("Timestamps require timezone")
        if record["updated_at"] < record["created_at"] or record["status"] not in STATUSES:
            raise MemoryError("Invalid timestamps/status")
        for field in ("title", "summary", "problem", "origin_key"):
            if not isinstance(record[field], str) or not record[field].strip():
                raise MemoryError(f"Empty {field}")
        if not isinstance(record["solution"], str):
            raise MemoryError("Invalid solution")
        for field in ("limitations", "recheck", "files", "components", "tags"):
            if not isinstance(record[field], list) or any(not isinstance(x, str) or not x.strip() for x in record[field]):
                raise MemoryError(f"Invalid {field}")
        evidence_ids = set()
        for field in ("evidence", "claims", "attempts", "checks", "related"):
            if not isinstance(record[field], list) or any(not isinstance(x, dict) for x in record[field]):
                raise MemoryError(f"Invalid {field}: expected list of objects")
        for item in record["evidence"]:
            if set(item) != {"id", "path", "sha256", "kind", "note"} or not re.fullmatch(r"E\d+", item["id"]):
                raise MemoryError("Invalid evidence")
            if item["id"] in evidence_ids:
                raise MemoryError("Duplicate evidence id")
            evidence_ids.add(item["id"])
            self.local(item["path"])
            if item["kind"] not in {"code", "test", "report", "document"} or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"]):
                raise MemoryError("Invalid evidence hash/kind")
            if not isinstance(item["note"], str):
                raise MemoryError("Invalid evidence note")
        def refs(items):
            if not isinstance(items, list) or any(x not in evidence_ids for x in items):
                raise MemoryError("Unknown evidence reference")
        for claim in [record["root_cause"], *record["claims"]]:
            if set(claim) != {"text", "state", "confidence", "evidence"} or not isinstance(claim["text"], str):
                raise MemoryError("Invalid claim")
            if claim["state"] not in STATES or claim["confidence"] not in CONFIDENCE:
                raise MemoryError("Invalid claim state/confidence")
            refs(claim["evidence"])
            if claim["state"] in {"confirmed", "refuted"} and not claim["evidence"]:
                raise MemoryError("Confirmed/refuted claims require evidence")
        for attempt in record["attempts"]:
            if set(attempt) != {"approach", "outcome", "reason", "evidence"} or attempt["outcome"] not in {"failed", "rejected", "succeeded", "not_tested"}:
                raise MemoryError("Invalid attempt")
            if not all(isinstance(attempt[x], str) for x in ("approach", "reason")):
                raise MemoryError("Invalid attempt text")
            refs(attempt["evidence"])
            if attempt["outcome"] in {"failed", "succeeded"} and not attempt["evidence"]:
                raise MemoryError("Observed attempts require evidence")
        for check in record["checks"]:
            if set(check) != {"command", "result", "environment", "evidence"} or check["result"] not in {"passed", "failed", "skipped", "not_run", "historical"}:
                raise MemoryError("Invalid check")
            if not all(isinstance(check[x], str) for x in ("command", "environment")):
                raise MemoryError("Invalid check text")
            refs(check["evidence"])
            if check["result"] != "not_run" and not check["evidence"]:
                raise MemoryError("Check results require evidence")
        for name in record["files"]:
            self.local(name)
        for relation in record["related"]:
            if set(relation) != {"task_id", "type", "reason"} or relation["type"] not in {"related_to", "supersedes", "recurrence_of"}:
                raise MemoryError("Invalid relation")
            self.task_dir(relation["task_id"])
            if relation["task_id"] == record["task_id"] or not isinstance(relation["reason"], str) or not relation["reason"].strip():
                raise MemoryError("Self relation or missing reason")
        git = record["git"]
        if set(git) != {"base_commit", "commits", "worktree_note"} or not isinstance(git["commits"], list) or not isinstance(git["worktree_note"], str):
            raise MemoryError("Invalid git metadata")
        for commit in [git["base_commit"], *git["commits"]]:
            if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit)):
                raise MemoryError("Git references must be full commit hashes or null")
        if any(not isinstance(c, str) for c in git["commits"]):
            raise MemoryError("Unknown fix commit is an empty commits list, not null entries")
        checkpoint = record["checkpoint"]
        if set(checkpoint) != {"summary", "next_steps", "questions"} or not isinstance(checkpoint["summary"], str):
            raise MemoryError("Invalid checkpoint")
        for field in ("next_steps", "questions"):
            if not isinstance(checkpoint[field], list) or any(not isinstance(x, str) for x in checkpoint[field]):
                raise MemoryError("Invalid checkpoint steps")
        assessment = record["assessment"]
        if set(assessment) != {"complexity", "risk", "basis"} or assessment["complexity"] not in {"unknown", "low", "medium", "high"} or assessment["risk"] not in {"unknown", "low", "medium", "high"} or not isinstance(assessment["basis"], str):
            raise MemoryError("Invalid assessment")
        if not isinstance(record["extensions"], dict):
            raise MemoryError("extensions must be an object")
        from tools.evidence_cas import NAMESPACE
        snapshots = record["extensions"].get(NAMESPACE, {})
        items = {item["id"]: item for item in record["evidence"]}
        if not isinstance(snapshots, dict) or snapshots.keys() - items.keys():
            raise MemoryError("Invalid CAS snapshot references")
        if any(k.startswith("evidence_cas.") and k != NAMESPACE for k in record["extensions"]):
            raise MemoryError("Unsupported CAS namespace")
        for identifier, ref in snapshots.items():
            self.cas.inspect_metadata(ref, items[identifier])
        if any(k.startswith("development_analytics.") and k != "development_analytics.v1" for k in record["extensions"]):
            raise MemoryError("Unsupported Analytics namespace")
        from tools.model_router import validate_history
        validate_history(self, record)
        from tools.development_analytics import validate_extension
        validate_extension(self, record)
        if record["status"] == "completed" and (not record["solution"] or not record["checks"] or not record["evidence"]):
            raise MemoryError("Completed tasks require solution, evidence and explicit checks")
        text = encoded(record).decode("utf-8")
        if SECRET.search(text) or PRIVATE.search(text):
            raise MemoryError("Possible secret or personal Telegram reference; redact before saving")
        if len(text) > 100_000:
            raise MemoryError("Record too large; link to technical evidence instead")

    def save(self, record, expected_revision: int):
        from tools.evidence_cas import NAMESPACE
        # Single writer across tasks also protects origin_key uniqueness.
        with self.lock():
            revisions = self.revisions(record["task_id"])
            old = self.latest(record["task_id"]) if revisions else None
            actual = old["revision"] if old else 0
            if actual != expected_revision:
                raise MemoryError(f"Revision conflict: expected {expected_revision}, actual {actual}")
            if old and any(record[k] != old[k] for k in ("task_id", "created_at", "origin_key")):
                raise MemoryError("Immutable identity changed")
            for other in self.all():
                if other["origin_key"] == record["origin_key"] and other["task_id"] != record["task_id"]:
                    raise MemoryError(f"Duplicate origin_key; use {other['task_id']}")
            record = json.loads(json.dumps(record))
            record["revision"] = actual + 1
            record["previous_sha256"] = digest(revisions[-1].read_bytes()) if revisions else None
            record["updated_at"] = now()
            previous_items = {it["id"]: it for it in old["evidence"]} if old else {}
            previous_snapshots = old["extensions"].get(NAMESPACE, {}) if old else {}
            if NAMESPACE in record["extensions"] and record["extensions"][NAMESPACE] != previous_snapshots:
                raise MemoryError("Only PM writer may assign CAS references")
            recovered = self.cas.index()
            snapshots = {}
            for item in record["evidence"]:
                identity = ("id", "path", "sha256", "kind")
                prior = previous_items.get(item["id"], {})
                if all(item.get(k) == prior.get(k) for k in identity):
                    ref = previous_snapshots.get(item["id"]) or recovered.get((item["path"], item["sha256"]))
                    if ref is None:
                        continue  # Keep a legacy reference without replacing its expected bytes.
                else:
                    try:
                        ref = self.cas.capture(item)
                    except FileNotFoundError as exc:
                        raise MemoryError(f"Missing evidence: {item['path']}") from exc
                    item["sha256"] = ref["sha256"]
                self.cas.read(ref)
                snapshots[item["id"]] = ref
            if snapshots:
                record["extensions"][NAMESPACE] = snapshots
            else:
                record["extensions"].pop(NAMESPACE, None)
            self.validate_record(record)
            for relation in record["related"]:
                self.latest(relation["task_id"])
            target = self.task_dir(record["task_id"]) / f"{record['revision']:06d}.json"
            if target.exists():
                raise MemoryError("Refusing to overwrite an immutable revision")
            atomic_write(target, encoded(record))
            return record

    def evidence_ref(self, record, item, recovered):
        from tools.evidence_cas import NAMESPACE
        return (record["extensions"].get(NAMESPACE, {}).get(item["id"])
                or recovered.get((item["path"], item["sha256"])))

    def restore_evidence(self, task_id, revision, identifier, output):
        from tools.evidence_cas import publish_once
        if not 1 <= revision <= 999999:
            raise MemoryError("Invalid evidence revision")
        record = read_json(self.task_dir(task_id) / f"{revision:06d}.json")
        item = next((it for it in record["evidence"] if it["id"] == identifier), None)
        if item is None:
            raise MemoryError("Unknown evidence identifier")
        ref = self.evidence_ref(record, item, self.cas.index())
        if ref is None:
            raise MemoryError("No verified CAS snapshot for this evidence")
        target = self.cas.eligible(output)
        if target.is_relative_to(self.home) or target.exists():
            raise MemoryError("Restore requires a new path outside canonical Project Memory")
        publish_once(target, self.cas.read(ref), ref["sha256"])
        return {"output": output, **ref}

    def freshness(self, record, *, recovered=None, objects=None):
        from tools.evidence_cas import file_hash
        recovered = self.cas.index() if recovered is None else recovered
        objects = {} if objects is None else objects
        changes = []
        for item in record["evidence"]:
            path = self.local(item["path"])
            try:
                state = "unchanged" if file_hash(path) == item["sha256"] else "changed"
            except FileNotFoundError:
                state = "missing"
            except OSError:
                state = "unreadable"
            ref = self.evidence_ref(record, item, recovered)
            snapshot = "unavailable"
            if ref:
                key = ref["sha256"], ref["size"]
                if key not in objects:
                    try:
                        self.cas.read(ref)
                        objects[key] = "verified"
                    except (ValueError, OSError):
                        objects[key] = "damaged"
                snapshot = objects[key]
            if state != "unchanged" or snapshot == "damaged":
                changes.append({"path": item["path"], "state": state, "snapshot": snapshot})
        return {"evidence": changes, "meaning": "Working tree drift and snapshot integrity are distinct; a snapshot does not prove current behavior"}

    def validate(self):
        from tools.evidence_cas import NAMESPACE
        errors, warnings, preserved, keys = [], [], [], {}
        objects, historical, references = {}, set(), {}
        try:
            recovered = self.cas.index()
        except (ValueError, TypeError, KeyError, OSError) as exc:
            recovered = {}
            errors.append(f"CAS recovery index: {exc}")
        for directory in sorted(self.tasks.glob("PM-*")):
            previous = None
            first = None
            for unexpected in directory.glob("*.json"):
                if not re.fullmatch(r"\d{6}\.json", unexpected.name):
                    errors.append(f"Unexpected revision filename: {unexpected.relative_to(self.root)}")
            for number, path in enumerate(self.revisions(directory.name), 1):
                try:
                    record = read_json(path)
                    self.validate_record(record)
                    if record["task_id"] != directory.name or record["revision"] != number or path.name != f"{number:06d}.json":
                        raise MemoryError("Revision gap or identity mismatch")
                    if record["previous_sha256"] != previous:
                        raise MemoryError("Broken revision hash chain")
                    if first and any(record[k] != first[k] for k in ("created_at", "origin_key")):
                        raise MemoryError("Changed immutable metadata")
                    historical.update((e["path"], e["sha256"]) for e in record["evidence"])
                    for ref in record["extensions"].get(NAMESPACE, {}).values():
                        references.setdefault((ref["sha256"], ref["size"]), ref)
                    first = first or record
                    previous = digest(path.read_bytes())
                except (ValueError, TypeError, KeyError, OSError) as exc:
                    errors.append(f"{path.relative_to(self.root)}: {exc}")
            if not self.revisions(directory.name):
                warnings.append(f"{directory.name}: no published revision; interrupted first write?")
        chains_valid = not errors or all(error.startswith("CAS recovery index:") for error in errors)
        for pair, ref in recovered.items():
            if pair not in historical:
                errors.append(f"CAS orphaned recovery mapping: {pair[0]} {pair[1]}")
            references.setdefault((ref["sha256"], ref["size"]), ref)
        for identity, ref in references.items():
            try:
                self.cas.read(ref)
                objects[identity] = "verified"
            except (ValueError, OSError) as exc:
                objects[identity] = "damaged"
                errors.append(f"CAS damaged evidence {ref['path']} ({ref['sha256']}): {exc}")
        if chains_valid:
            records = self.all()
            ids = {r["task_id"] for r in records}
            for record in records:
                key = record["origin_key"]
                if key in keys:
                    errors.append(f"Duplicate origin_key: {key}")
                keys[key] = record["task_id"]
                for relation in record["related"]:
                    if relation["task_id"] not in ids:
                        errors.append(f"Dangling relation: {record['task_id']} -> {relation['task_id']}")
                for change in self.freshness(record, recovered=recovered, objects=objects)["evidence"]:
                    destination = preserved if change["snapshot"] == "verified" else warnings
                    destination.append(f"{record['task_id']}: {change['state']} evidence {change['path']}")
                for name in record["files"]:
                    if not self.local(name).is_file():
                        warnings.append(f"{record['task_id']}: missing related file {name}")
                for commit in filter(None, [record["git"]["base_commit"], *record["git"]["commits"]]):
                    result = subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=self.root, capture_output=True)
                    if result.returncode:
                        warnings.append(f"{record['task_id']}: commit unavailable locally: {commit}")
        for path in self.tasks.rglob(".pending-*"):
            warnings.append(f"Unpublished interrupted write: {path.relative_to(self.root)}; inspect, never auto-promote")
        try:
            storage = self.cas.stats()
            if storage["pending_files"]:
                warnings.append(f"CAS unpublished temporary files: {storage['pending_files']}")
        except (ValueError, TypeError, KeyError, OSError) as exc:
            errors.append(f"CAS storage policy: {exc}")
            storage = {}
        return {"schema_version": VERSION, "errors": errors, "warnings": warnings, "preserved": preserved, "cas": storage}

    def inventory(self, headings_only=False):
        # Inventory metadata only. No raw runtime files, logs or user data.
        paths = [self.root / n for n in ("AGENTS.md", "DOCKER_WINDOWS10.md")]
        paths += sorted((self.root / "docs").rglob("*"))
        entries = []
        for path in paths:
            if not path.is_file() or path.is_relative_to(self.home):
                continue
            if headings_only and path.suffix != ".md":
                continue
            name = path.relative_to(self.root).as_posix()
            self.local(name)
            if name == "AGENTS.md" or name.endswith("development-map.md"):
                category = "agent-instructions"
            elif name.endswith(("stability-plan.md", "stability-audit-register.csv")) and "stability-history/" not in name:
                category = "active-tracker"
            elif "/audits/" in name:
                category = "historical-report" if path.suffix == ".md" else "historical-evidence"
            elif path.name in {"SQLITE_MIGRATION_PLAN.md", "studio_game_draft.md"}:
                category = "historical-plan" if "MIGRATION" in path.name else "design-draft"
            elif path.name == "project-context.md":
                category = "permanent-decisions"
            else:
                category = "technical-reference"
            data = path.read_bytes()
            headings = []
            if path.suffix == ".md":
                headings = [line.lstrip("# ") for line in data.decode("utf-8-sig").splitlines() if re.match(r"^#{1,3} ", line)]
                if category.startswith("historical"):
                    headings = headings[:1]  # Subheadings can name real participants.
                headings = [h for h in headings if not SECRET.search(h) and not PRIVATE.search(h)]
            entries.append({"path": name, "category": category, "sha256": digest(data), "bytes": len(data), "headings": headings})
        return entries

    def documents(self, records=None):
        docs = []
        for record in (self.all() if records is None else sorted(records, key=lambda row: row["task_id"])):
            body = " ".join([record["summary"], record["problem"], record["root_cause"]["text"], record["solution"], *record["tags"], *record["components"], *record["files"], *record["recheck"], *record["limitations"], *[a["approach"] + " " + a["reason"] for a in record["attempts"]], *[c["text"] for c in record["claims"]]])
            docs.append((record["task_id"], "task", record["title"], body, self.ref(record), record["status"]))
        for entry in self.inventory(headings_only=True):
            if not entry["headings"]:
                continue
            # Legacy reports may contain personal examples. Index headings only.
            docs.append((entry["path"], entry["category"], entry["headings"][0], " ".join(entry["headings"]), entry["path"], "historical-unreviewed" if entry["category"].startswith("historical") else "reference"))
        import csv
        register = self.root / "docs/audits/stability-audit-register.csv"
        if register.is_file():
            with register.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    # Do not copy observations with names/IDs into a new index.
                    title = row.get("id", "") + " " + row.get("область", "")
                    docs.append(("legacy:" + row.get("id", ""), "legacy-register", title, title, register.relative_to(self.root).as_posix(), "historical-unreviewed"))
        return docs

    @staticmethod
    def populate_index(conn, docs, fingerprint):
        with conn:
            conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("CREATE VIRTUAL TABLE search USING fts5(id UNINDEXED, kind UNINDEXED, title, body, path UNINDEXED, status UNINDEXED, tokenize='unicode61')")
            conn.executemany("INSERT INTO search VALUES (?,?,?,?,?,?)", docs)
            conn.execute("INSERT INTO metadata VALUES ('fingerprint',?)", (fingerprint,))

    def search(self, query, limit=8, *, records=None):
        tokens = re.findall(r"\w+", query.casefold(), re.UNICODE)[:24]
        if not tokens:
            return []
        expanded = set(tokens)
        for concept, words in ALIASES.items():
            if any(t == concept or any((w.startswith(t) or t.startswith(w)) and len(t) >= 4 for w in words) for t in tokens):
                expanded.update([concept, *words])
        expression = " OR ".join('"' + t.replace('"', '""') + '"*' for t in sorted(expanded))
        records = self.all() if records is None else records
        by_id = {record["task_id"]: record for record in records}
        docs = self.documents(records)
        fingerprint = digest(encoded(docs))
        statement = "SELECT id,kind,title,path,status FROM search WHERE search MATCH ? ORDER BY (kind='task') DESC, bm25(search) LIMIT ?"
        args = (expression, max(1, min(limit, 50)))
        path = self.cache / "search.sqlite3"
        rows = None
        if path.is_file():
            try:
                # Check the fingerprint and read search rows under one SQLite snapshot.
                with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as conn:
                    conn.execute("BEGIN")
                    prior = conn.execute("SELECT value FROM metadata WHERE key='fingerprint'").fetchone()
                    if prior == (fingerprint,):
                        rows = conn.execute(statement, args).fetchall()
            except sqlite3.DatabaseError:
                pass  # The cache is disposable. Canonical records were read above.
        if rows is None:
            try:
                with contextlib.closing(sqlite3.connect(":memory:")) as conn:
                    self.populate_index(conn, docs, fingerprint)
                    rows = conn.execute(statement, args).fetchall()
            except sqlite3.DatabaseError as exc:
                raise MemoryError("FTS5 unavailable; use rg over canonical tasks as fallback") from exc
        results = [dict(zip(("id", "kind", "title", "path", "status"), row)) for row in rows]
        for result in results:
            if result["kind"] == "task":
                result["freshness"] = self.freshness(by_id[result["id"]])
                result["superseded_by"] = [r["task_id"] for r in records if any(x["type"] == "supersedes" and x["task_id"] == result["id"] for x in r["related"])]
        return results

    def reindex(self):
        with self.lock():
            docs = self.documents()
            path = self.cache / "search.sqlite3"
            fd, temporary = tempfile.mkstemp(prefix=".search-", suffix=".sqlite3", dir=self.cache)
            os.close(fd)
            try:
                with contextlib.closing(sqlite3.connect(temporary)) as conn:
                    self.populate_index(conn, docs, digest(encoded(docs)))
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        return {"indexed": len(docs)}

    def related(self, task_id, limit=8):
        source = self.latest(task_id)
        return self._related(source, self.all(), limit)

    def _related(self, source, records, limit):
        matches = []
        for other in records:
            if other["task_id"] == source["task_id"]:
                continue
            overlap = {field: sorted(set(source[field]) & set(other[field])) for field in ("tags", "components", "files")}
            explicit = [r for r in source["related"] if r["task_id"] == other["task_id"]]
            score = sum(len(x) for x in overlap.values()) + 10 * len(explicit)
            if score:
                matches.append({"id": other["task_id"], "title": other["title"], "path": self.ref(other), "score": score, "overlap": overlap, "explicit": explicit})
        return {"candidates": sorted(matches, key=lambda x: (-x["score"], x["id"]))[:limit], "warning": "Shared symptoms/components suggest a review, not the same root cause. A systemic cause remains a hypothesis until reproduced."}

    def context(self, query="", limit=5):
        records = sorted(self.all(), key=lambda r: r["updated_at"], reverse=True)
        by_id = {r["task_id"]: r for r in records}
        def short(r):
            return {"task_id": r["task_id"], "title": r["title"], "status": r["status"], "occurred_on": r["occurred_on"], "updated_at": r["updated_at"], "revision": r["revision"], "path": self.ref(r), "checkpoint": r["checkpoint"], "changed_evidence": self.freshness(r)["evidence"]}
        open_tasks = [r for r in records if r["status"] in {"planned", "active", "blocked"}]
        found = self.search(query, limit, records=records) if query else []
        return {"schema_version": VERSION, "permanent": ["AGENTS.md", "docs/architecture.md", "docs/project-context.md", "docs/known-issues.md"], "open_total": len(open_tasks), "open": [short(r) for r in open_tasks[:limit]], "recent": [short(r) for r in records[:limit]], "matches": found, "recurrence_candidates": {r["id"]: self._related(by_id[r["id"]], records, 3) for r in found if r["kind"] == "task"}, "warning": "Read current code and evidence before acting. Legacy status is historical; this output does not verify deployment."}

    def summary(self, period):
        if not re.fullmatch(r"\d{4}(?:-\d{2})?", period):
            raise MemoryError("Period must be YYYY or YYYY-MM")
        dt.date.fromisoformat(period + ("-01" if len(period) == 7 else "-01-01"))
        with self.lock():
            records = [r for r in self.all() if r["occurred_on"].startswith(period)]
            sources = [{"task_id": r["task_id"], "path": self.ref(r), "sha256": digest(self.local(self.ref(r)).read_bytes())} for r in records]
            lines = [f"# Project Memory: {period}", "", "Сводка по дате события occurred_on; состояние записей на момент генерации.", "Не является новой проверкой кода или приёмкой периода. Детали и прежние версии сохранены.", "", "## Задачи и решения", ""]
            for r in records:
                link = "../../../" + self.ref(r)
                lines += [f"### {r['title']}", "", f"[{r['task_id']} rev {r['revision']}]({link}) — {r['status']}", "", r["summary"], "", f"Причина ({r['root_cause']['state']}, {r['root_cause']['confidence']}): {r['root_cause']['text']}", "", "Решение: " + (r["solution"] or "Пока не принято"), ""]
                lines += ["- Ограничение: " + x for x in r["limitations"]]
                lines += ["- Следующий шаг: " + x for x in r["checkpoint"]["next_steps"]]
                lines += [""]
            groups = {}
            for r in records:
                for tag in r["tags"]:
                    groups.setdefault(tag, []).append(r)
            lines += ["## Повторяющиеся области", "", "Общие метки — кандидаты на системное исследование, не доказательство общей причины.", ""]
            for tag, members in sorted(groups.items()):
                if len(members) > 1:
                    lines.append("- " + tag + ": " + ", ".join(f"[{r['task_id']}](../../../{self.ref(r)})" for r in members))
            if len(period) == 4:
                lines += ["", "## Месячные сводки", ""]
                lines += [f"- [{p.stem}]({p.name})" for p in sorted((self.home / "summaries").glob(period + "-??.md"))]
            lines += ["", "## Постоянные знания", "", "Актуальные правила: [архитектура](../../architecture.md), [решения](../../project-context.md), [ограничения](../../known-issues.md).", ""]
            content = "\n".join(lines).encode("utf-8")
            months = {p.name: digest(p.read_bytes()) for p in sorted((self.home / "summaries").glob(period + "-??.md"))} if len(period) == 4 else {}
            manifest = {"schema_version": VERSION, "period": period, "generated_at": now(), "sources": sources, "months": months, "summary_sha256": digest(content)}
            folder = self.home / "summaries"
            atomic_write(folder / f"{period}.md", content)
            atomic_write(folder / f"{period}.sources.json", encoded(manifest))
            return {"period": period, "tasks": len(records), "path": (folder / f"{period}.md").relative_to(self.root).as_posix()}

    def summary_status(self):
        result = []
        records = None
        for markdown in sorted((self.home / "summaries").glob("*.md")):
            if not markdown.with_suffix(".sources.json").is_file():
                result.append({"period": markdown.stem, "stale": True, "reason": "missing source manifest; regenerate summary"})
        for path in sorted((self.home / "summaries").glob("*.sources.json")):
            m = read_json(path)
            if records is None:
                records = self.all()
            current = {r["task_id"]: self.ref(r) for r in records if r["occurred_on"].startswith(m["period"])}
            recorded = {s["task_id"]: s["path"] for s in m["sources"]}
            changed = current != recorded
            for source in m["sources"]:
                p = self.local(source["path"])
                changed |= not p.is_file() or digest(p.read_bytes()) != source["sha256"]
            markdown = path.with_name(m["period"] + ".md")
            changed |= not markdown.is_file() or digest(markdown.read_bytes()) != m["summary_sha256"]
            if len(m["period"]) == 4:
                months = {p.name: digest(p.read_bytes()) for p in sorted(path.parent.glob(m["period"] + "-??.md"))}
                changed |= months != m.get("months", {})
            result.append({"period": m["period"], "stale": bool(changed)})
        return result


def main(argv=None):
    # Windows redirected stdout otherwise uses a legacy code page. JSON exchange
    # must stay UTF-8 even when the invoking shell has a different console locale.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("new")
    new.add_argument("--title", required=True)
    new.add_argument("--key", required=True, help="Stable unique semantic key; prevents duplicate imports/tasks")
    new.add_argument("--date", default=dt.date.today().isoformat())
    show = sub.add_parser("show")
    show.add_argument("task_id")
    show.add_argument("--revision", type=int)
    restore = sub.add_parser("restore-evidence")
    restore.add_argument("task_id")
    restore.add_argument("revision", type=int)
    restore.add_argument("evidence_id")
    restore.add_argument("--out", required=True, help="New repository-relative POSIX path")
    sub.add_parser("cas-status")
    save = sub.add_parser("save")
    save.add_argument("--file", type=Path, required=True)
    save.add_argument("--expected-revision", type=int, required=True)
    checkpoint = sub.add_parser("checkpoint")
    checkpoint.add_argument("task_id")
    checkpoint.add_argument("--summary", required=True)
    checkpoint.add_argument("--next", action="append", default=[])
    checkpoint.add_argument("--status", choices=sorted(STATUSES))
    checkpoint.add_argument("--expected-revision", type=int, required=True)
    for name in ("search", "context"):
        cmd = sub.add_parser(name)
        cmd.add_argument("query", nargs="?", default="")
        cmd.add_argument("--limit", type=int, default=5)
    related = sub.add_parser("related")
    related.add_argument("task_id")
    listing = sub.add_parser("list")
    listing.add_argument("--status", choices=sorted(STATUSES))
    listing.add_argument("--limit", type=int, default=10)
    listing.add_argument("--offset", type=int, default=0)
    summary = sub.add_parser("summary")
    summary.add_argument("period")
    analytics = sub.add_parser("analytics", help="On-demand Development Analytics JSON report")
    analytics.add_argument("--since")
    analytics.add_argument("--until")
    analytics.add_argument("--category")
    analytics.add_argument("--complexity")
    analytics.add_argument("--compact", action="store_true")
    for name in ("validate", "inventory", "export", "reindex"):
        sub.add_parser(name)
    args = parser.parse_args(argv)
    memory = Memory(args.root)
    try:
        if args.command == "analytics":
            from tools.development_analytics import Analytics, compact_report
            result = Analytics(memory).report(since=args.since, until=args.until, category=args.category, complexity=args.complexity)
            if args.compact:
                result = compact_report(result)
        elif args.command == "new":
            result = memory.save(memory.template(args.title, args.key, args.date), 0)
        elif args.command == "show":
            result = read_json(memory.task_dir(args.task_id) / f"{args.revision:06d}.json") if args.revision else memory.latest(args.task_id)
        elif args.command == "restore-evidence":
            result = memory.restore_evidence(args.task_id, args.revision, args.evidence_id, args.out)
        elif args.command == "cas-status":
            result = memory.cas.stats()
        elif args.command == "save":
            result = memory.save(read_json(args.file), args.expected_revision)
        elif args.command == "checkpoint":
            result = memory.latest(args.task_id)
            result["checkpoint"]["summary"] = args.summary
            result["checkpoint"]["next_steps"] = args.next
            if args.status:
                result["status"] = args.status
            result = memory.save(result, args.expected_revision)
        elif args.command == "search":
            result = memory.search(args.query, args.limit)
        elif args.command == "related":
            result = memory.related(args.task_id)
        elif args.command == "list":
            records = sorted((r for r in memory.all() if not args.status or r["status"] == args.status), key=lambda r: r["updated_at"], reverse=True)
            offset, limit = max(0, args.offset), max(1, min(50, args.limit))
            result = {"total": len(records), "offset": offset, "tasks": [{"task_id": r["task_id"], "title": r["title"], "status": r["status"], "path": memory.ref(r)} for r in records[offset:offset + limit]]}
        elif args.command == "context":
            result = memory.context(args.query, max(1, min(args.limit, 20)))
            result["summaries"] = memory.summary_status()
        elif args.command == "summary":
            result = memory.summary(args.period)
        elif args.command == "inventory":
            result = {"schema_version": VERSION, "entries": memory.inventory()}
            atomic_write(memory.home / "inventory.json", encoded(result))
            result = {"entries": len(result["entries"]), "path": "docs/project-memory/inventory.json"}
        elif args.command == "export":
            result = {"schema_version": VERSION, "kind": "project-memory.tasks", "tasks": memory.all()}
        elif args.command == "reindex":
            result = memory.reindex()
        else:
            result = memory.validate()
            result["summaries"] = memory.summary_status() if not result["errors"] else []
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if isinstance(result, dict) and result.get("errors") else 0
    except (MemoryError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
