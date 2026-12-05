"""Install, check, update or roll back the Project Memory Portable package."""
from __future__ import annotations

import argparse
import json
from pathlib import Path, PurePosixPath
import sqlite3
import sys

KIT = Path(__file__).resolve().parent
PAYLOAD = KIT / "payload"
if PAYLOAD.is_dir():
    sys.path.insert(0, str(PAYLOAD))
else:
    sys.path.insert(0, str(KIT.parent))

from tools.project_memory import Memory, MemoryError, atomic_write, digest, encoded, read_json

VERSION = "1.1.0"
MARKER = "docs/project-memory-portable/installed.json"
TOOLS = {"project_memory", "model_router", "development_analytics", "project_memory_portable", "evidence_cas", "pm_kit_upgrade"}
TESTS = {"project_memory", "model_router", "development_analytics", "project_memory_portable", "evidence_cas", "pm_kit_upgrade"}


def allowed(name):
    p = PurePosixPath(name)
    if p.as_posix() != name:
        return False
    return (name in {"tools/__init__.py", "tests/__init__.py", "docs/project-memory/contract.md",
                     "docs/project-memory/task.schema.json", "docs/project-memory/PORTABLE.md",
                     "docs/model-router/catalog.json", "docs/model-router/client.json",
                     "docs/model-router/client.test-fixture.json", "docs/model-router/example.json",
                     "docs/model-router/run-example.json", "docs/development-analytics/event.schema.json"}
            or name in {f"tools/{stem}.py" for stem in TOOLS}
            or name in {f"tests/test_{stem}.py" for stem in TESTS}
            or name in {f"docs/project-memory-portable/schemas/{stem}.schema.json"
                        for stem in ("contract", "handoff", "project", "state")})


def sha(path):
    return digest(path.read_bytes()) if path.is_file() else None


def checked_path(root, name):
    path = root / name
    if path.resolve() != path:
        raise MemoryError(f"Managed path traverses a symlink: {name}")
    return path


class Upgrade:
    def __init__(self, kit, root):
        kit = kit.resolve()
        self.payload = kit / "payload"
        self.root = root.resolve()
        self.memory = Memory(self.root)
        self.manifest = read_json(kit / "MANIFEST.json")
        self.backup = self.root / ".project-memory" / "updates" / VERSION
        self.journal = self.backup / "journal.json"
        if self.backup.resolve() != self.backup:
            raise MemoryError("Update backup traverses a symlink")
        self.marker = checked_path(self.root, MARKER)
        if (self.manifest.get("version") != VERSION or self.manifest.get("format") != 1
                or self.manifest.get("kind") not in {"full", "update"}):
            raise MemoryError("Unsupported package format or version")
        self.files = self.manifest["files"]
        if not self.files:
            raise MemoryError("Empty package")
        for name, info in self.files.items():
            if not allowed(name) or set(info) != {"sha256", "previous_sha256"}:
                raise MemoryError(f"Unexpected managed component: {name}")
            if sha(checked_path(self.payload, name)) != info["sha256"]:
                raise MemoryError(f"Payload SHA mismatch: {name}")

    def state(self):
        return read_json(self.journal) if self.journal.exists() else None

    def check(self):
        if sys.version_info < (3, 10):
            raise MemoryError("Python 3.10+ required")
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(value)")
        mode = self.manifest["kind"]
        state = self.state()
        if state and state["status"] in {"applying", "rolling_back"}:
            raise MemoryError("Interrupted transaction; run rollback before retrying")
        if self.marker.exists():
            if (read_json(self.marker) == {"version":VERSION}
                    and all(sha(checked_path(self.root, p)) == i["sha256"] for p,i in self.files.items())):
                return {"status":"already_installed","version":VERSION}
            raise MemoryError("Installed marker or managed files differ from package")
        for path, info in self.files.items():
            current = sha(checked_path(self.root,path))
            expected = info["previous_sha256"] if mode == "update" else None
            if current != expected:
                raise MemoryError(f"Compatibility conflict: {path}")
        if mode == "update":
            from tools.project_memory_portable import identity
            identity(self.memory)
            report = self.memory.validate()
            if report["errors"]:
                raise MemoryError("Existing PM is invalid: " + "; ".join(report["errors"]))
        elif self.memory.tasks.exists() or (self.root/"docs/project-identity.json").exists():
            raise MemoryError("Existing PM requires the update package")
        return {"status":"compatible", "mode":mode, "version":VERSION}

    def apply(self):
        with self.memory.lock():
            result = self.check()
            if result["status"] == "already_installed":
                return result
            planned = {name:{"before":sha(checked_path(self.root,name)),"after":info["sha256"]}
                       for name,info in self.files.items()}
            for name, info in planned.items():
                if info["before"] is not None:
                    old = checked_path(self.root,name).read_bytes()
                    if digest(old) != info["before"]:
                        raise MemoryError(f"Managed component changed during backup: {name}")
                    atomic_write(checked_path(self.backup/"files",name),old)
            state = {"version":VERSION,"status":"applying","files":planned}
            atomic_write(self.journal,encoded(state))
            try:
                for name, info in planned.items():
                    target = checked_path(self.root,name)
                    data = checked_path(self.payload,name).read_bytes()
                    if sha(target) != info["before"] or digest(data) != info["after"]:
                        raise MemoryError(f"Component changed during update: {name}")
                    atomic_write(target,data)
                if self.memory.validate()["errors"]:
                    raise MemoryError("Project validation failed after update")
                atomic_write(self.marker,encoded({"version":VERSION}))
                state["status"] = "installed"
                atomic_write(self.journal,encoded(state))
            except BaseException:
                self._rollback(state)
                raise
            return {"status":"installed","version":VERSION,"backup":str(self.backup)}

    def rollback(self):
        with self.memory.lock():
            state = self.state()
            if not state:
                raise MemoryError("No update transaction to roll back")
            return self._rollback(state)

    def _rollback(self,state):
        if state["version"] != VERSION or set(state["files"]) != set(self.files):
            raise MemoryError("Backup journal is incompatible with this package")
        for name, info in state["files"].items():
            if (info["before"] != self.files[name]["previous_sha256"]
                    or info["after"] != self.files[name]["sha256"]):
                raise MemoryError(f"Backup journal component differs: {name}")
            current = sha(checked_path(self.root,name))
            if current not in {info["before"],info["after"]}:
                raise MemoryError(f"Rollback would overwrite a local edit: {name}")
            if info["before"] is not None and sha(checked_path(self.backup/"files",name)) != info["before"]:
                raise MemoryError(f"Backup SHA mismatch: {name}")
        if self.marker.exists() and read_json(self.marker) != {"version":VERSION}:
            raise MemoryError("Rollback marker differs")
        state["status"] = "rolling_back"
        atomic_write(self.journal,encoded(state))
        for name, info in state["files"].items():
            path = checked_path(self.root,name)
            if sha(path) == info["before"]:
                continue
            if info["before"] is None:
                path.unlink()
            else:
                atomic_write(path,checked_path(self.backup/"files",name).read_bytes())
        self.marker.unlink(missing_ok=True)
        state["status"] = "rolled_back"
        atomic_write(self.journal,encoded(state))
        return {"status":"rolled_back","version":VERSION}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("check","apply","rollback"))
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("--kit",type=Path,default=KIT)
    args = parser.parse_args(argv)
    try:
        from json import dumps
        result=getattr(Upgrade(args.kit.resolve(),args.root),args.command)()
        print(dumps(result,ensure_ascii=True))
    except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
        print(json.dumps({"error":str(exc)},ensure_ascii=True),file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
