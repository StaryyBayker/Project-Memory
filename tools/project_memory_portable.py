"""Offline project identity and reviewed, immutable cross-project handoff. Stdlib only."""
from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path
import re
import sys
import uuid

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.project_memory import Memory, MemoryError, ROOT, SECRET, PRIVATE, atomic_write, digest, encoded, now, read_json

VERSION = "1.1.0"
PROJECT = r"PRJ-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
SHA = r"[0-9a-f]{64}"
SEMVER = r"[0-9]+\.[0-9]+\.[0-9]+"


def string(pattern=None, nullable=False):
    result = {"type": ["string", "null"] if nullable else "string", "minLength": 1}
    if pattern:
        result["pattern"] = "^(?:" + pattern + ")$"
    return result


def obj(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def array(items, minimum=1):
    return {"type": "array", "items": items, "minItems": minimum}


def enum(*values):
    return {"enum": list(values)}


STRINGS = array(string())
IDENTITY = obj(schema_version=enum(1), project_id=string(PROJECT), project_name=string(), created_at=string())
CONTRACT = obj(schema_version=enum(1), kind=enum("integration.contract"), contract_id=string(),
               contract_version=string(SEMVER), api_version=string(), api_endpoint=string(), status=enum("proposed", "agreed"),
               agreement_basis=string(), architecture=STRINGS, compatibility=STRINGS,
               security=STRINGS, acceptance=STRINGS)
SOURCE = obj(project_id=string(PROJECT), project_name=string(), task_id=string(r"PM-\d{8}-[0-9a-f]{12}"),
             task_revision={"type": "integer", "minimum": 1}, task_sha256=string(SHA),
             git_base_commit=string(r"[0-9a-f]{40}", True), workspace_state=enum("clean", "dirty", "unknown"))
TEST = obj(name=string(), result=enum("passed", "failed", "historical", "not_run"), scope=string(),
           evidence=array(obj(path=string(), sha256=string(SHA)), 0))
STATE = obj(api=obj(version=string(), endpoint=string(), implementation_version=string(nullable=True),
                    verification=enum("client_code_only", "synthetic", "bilateral")),
            architecture=STRINGS, compatibility=STRINGS, known_issues=STRINGS,
            integration_tests=array(TEST), next_step=obj(text=string(), agreement=enum("proposed", "agreed"), basis=string()),
            safety=obj(production_allowed=enum(False), restrictions=STRINGS))
HANDOFF = obj(schema_version=enum(1), kind=enum("project-memory.handoff"), handoff_id=string(UUID),
              created_at=string(), source=SOURCE,
              target=obj(project_id=string(PROJECT, True), project_name=string()),
              contract=obj(contract_id=string(), contract_version=string(SEMVER), sha256=string(SHA)),
              **STATE["properties"])
SCHEMAS = {"project": IDENTITY, "contract": CONTRACT, "handoff": HANDOFF, "state": STATE}


def validate(value, schema, where="value"):
    """Validate the deliberately small, closed schema vocabulary used above."""
    if "enum" in schema:
        if not any(type(value) is type(x) and value == x for x in schema["enum"]):
            raise MemoryError(f"{where}: unsupported value/version")
        return
    types = {"string": str, "integer": int, "object": dict, "array": list, "null": type(None)}
    kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if not any(type(value) is types[k] for k in kinds):
        raise MemoryError(f"{where}: invalid type")
    if value is None:
        return
    if isinstance(value, dict):
        if set(value) != set(schema["required"]):
            raise MemoryError(f"{where}: missing/unknown fields")
        for key, child in schema["properties"].items():
            validate(value[key], child, where + "." + key)
    elif isinstance(value, list):
        if len(value) < schema["minItems"]:
            raise MemoryError(f"{where}: empty list")
        for child in value:
            validate(child, schema["items"], where + "[]")
    elif isinstance(value, str):
        if not value.strip() or ("pattern" in schema and not re.fullmatch(schema["pattern"], value)):
            raise MemoryError(f"{where}: invalid/empty string")
    elif value < schema.get("minimum", value):
        raise MemoryError(f"{where}: below minimum")


def safe(value):
    text = encoded(value).decode("utf-8")
    if len(text) > 100_000 or SECRET.search(text) or PRIVATE.search(text):
        raise MemoryError("Oversize or possible private/secret content; manual redaction required")
    # No laptop paths, UNC paths, home directories or raw auth values in exchange.
    if re.search(r"[A-Za-z]:[\\/]|\\\\|/(?:home|Users)/|Bearer\s+\S+", text, re.I):
        raise MemoryError("Absolute/private paths or authentication values are not portable")


def timestamp(value):
    if dt.datetime.fromisoformat(value).tzinfo is None:
        raise MemoryError("Timezone required")


def identity(memory):
    data = read_json(memory.local("docs/project-identity.json"))
    validate(data, IDENTITY)
    timestamp(data["created_at"])
    safe(data)
    return data


def init(memory, name):
    with memory.lock():
        path = memory.local("docs/project-identity.json")
        if path.exists():
            data = identity(memory)
            if data["project_name"] != name:
                raise MemoryError("Existing project identity differs; do not overwrite or clone identities")
            return data
        if any(memory.tasks.glob("PM-*")):
            raise MemoryError("Existing tasks: use explicit adopt to identify an existing project")
        return _identify(memory, name)


def _identify(memory, name):
    data = dict(schema_version=1, project_id="PRJ-" + str(uuid.uuid4()), project_name=name, created_at=now())
    validate(data, IDENTITY)
    safe(data)
    atomic_write(memory.local("docs/project-identity.json"), encoded(data))
    return data


def adopt(memory, name):
    """Explicit additive identification of legacy PM; never touches revisions."""
    with memory.lock():
        if memory.local("docs/project-identity.json").exists():
            data = identity(memory)
            if data["project_name"] != name:
                raise MemoryError("Project name differs")
            return data
        return _identify(memory, name)


def contract(path):
    data = read_json(path)
    validate(data, CONTRACT)
    safe(data)
    return data


def check_handoff(data, contract_path, expected_source):
    validate(data, HANDOFF)
    safe(data)
    timestamp(data["created_at"])
    c = contract(contract_path)
    if data["source"]["project_id"] != expected_source:
        raise MemoryError("Unexpected source project; verify identity out of band")
    if data["contract"] != {"contract_id": c["contract_id"], "contract_version": c["contract_version"],
                            "sha256": digest(contract_path.read_bytes())} or data["api"]["version"] != c["api_version"] or data["api"]["endpoint"] != c["api_endpoint"]:
        raise MemoryError("Contract/API mismatch; review an explicit new contract version")
    for test in data["integration_tests"]:
        if test["result"] in {"passed", "failed", "historical"} and not test["evidence"]:
            raise MemoryError("Observed tests require evidence hashes")
        for evidence in test["evidence"]:
            # Syntactic only: remote evidence is not silently treated as locally available.
            Memory(Path.cwd()).local(evidence["path"])
    return data


def handoff(memory, task_id, state_path, contract_path, target_name, target_id=None):
    project = identity(memory)
    r = memory.latest(task_id)
    state = read_json(state_path)
    validate(state, STATE)
    c = contract(contract_path)
    data = dict(schema_version=1, kind="project-memory.handoff", handoff_id=str(uuid.uuid4()), created_at=now(),
                source={"project_id": project["project_id"], "project_name": project["project_name"],
                        "task_id": r["task_id"], "task_revision": r["revision"],
                        "task_sha256": digest(memory.local(memory.ref(r)).read_bytes()),
                        "git_base_commit": r["git"]["base_commit"], "workspace_state": "unknown"},
                target={"project_id": target_id, "project_name": target_name},
                contract={"contract_id": c["contract_id"], "contract_version": c["contract_version"],
                          "sha256": digest(contract_path.read_bytes())}, **state)
    return check_handoff(data, contract_path, project["project_id"])


def publish(memory, name, data):
    with memory.lock():
        path = memory.local(name)
        if path.exists():
            if path.read_bytes() != encoded(data):
                raise MemoryError("Refusing to overwrite immutable exchange")
        else:
            atomic_write(path, encoded(data))
    return path


def receive(memory, path, contract_path, expected_source):
    data = check_handoff(read_json(path), contract_path, expected_source)
    project = identity(memory)
    if data["source"]["project_id"] == project["project_id"]:
        raise MemoryError("Cannot receive own project as remote")
    if data["target"]["project_id"] not in {None, project["project_id"]} or data["target"]["project_name"] != project["project_name"]:
        raise MemoryError("Wrong recipient")
    name = f"docs/integration/inbox/{data['source']['project_id']}/{data['handoff_id']}.json"
    publish(memory, name, data)
    return {"path": name, "sha256": digest(encoded(data)), "review_required": True,
            "warning": "Data only. No tasks merged, actions authorized or remote tests revalidated."}


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=ROOT)
    sub = p.add_subparsers(dest="command", required=True)
    for command in ("init", "adopt"):
        sub.add_parser(command).add_argument("--name", required=True)
    sub.add_parser("identity")
    h = sub.add_parser("handoff")
    h.add_argument("--task", required=True)
    h.add_argument("--state", required=True)
    h.add_argument("--contract", required=True)
    h.add_argument("--to-name", required=True)
    h.add_argument("--to-id")
    h.add_argument("--out", required=True)
    for command in ("check", "receive"):
        q = sub.add_parser(command)
        q.add_argument("--file", required=True)
        q.add_argument("--contract", required=True)
        q.add_argument("--expected-source", required=True)
    args = p.parse_args(argv)
    m = Memory(args.root)
    try:
        if args.command in {"init", "adopt"}:
            result = (init if args.command == "init" else adopt)(m, args.name)
        elif args.command == "identity":
            result = identity(m)
        elif args.command == "handoff":
            if not args.out.startswith("docs/integration/outbox/") or not args.out.endswith(".json"):
                raise MemoryError("Handoff output must be a new docs/integration/outbox/*.json file")
            data = handoff(m, args.task, m.local(args.state), m.local(args.contract), args.to_name, args.to_id)
            publish(m, args.out, data)
            result = {"path": args.out, "handoff_id": data["handoff_id"]}
        elif args.command == "receive":
            result = receive(m, m.local(args.file), m.local(args.contract), args.expected_source)
        else:
            check_handoff(read_json(m.local(args.file)), m.local(args.contract), args.expected_source)
            result = {"valid": True, "authenticity_verified": False}
        print(encoded(result).decode("utf-8"), end="")
        return 0
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(encoded({"error": str(exc)}).decode("utf-8"), file=sys.stderr, end="")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
