"""Local, append-only evidence snapshots. All mutations use the PM writer lock."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import tempfile

from tools.project_memory import MemoryError, SECRET, atomic_write, digest, encoded, read_json

NAMESPACE = "evidence_cas.v1"
SHA = re.compile(r"[a-f0-9]{64}\Z")
TEXT = {".md", ".txt", ".json", ".jsonl", ".csv", ".yaml", ".yml", ".toml", ".ini", ".py",
        ".cmd", ".bat", ".ps1", ".sh", ".log", ".html", ".css", ".js", ".sql", ".xml"}
PRIVATE_PART = re.compile(r"^(?:\.env|\.git|\.ssh|\.aws|\.codex|runtime|models|data|venv|backups|"
                          r"auth|token|password|credential|secret|cookie|session|id_rsa|id_ed25519)", re.I)
CREDENTIAL = re.compile(r"(?:(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}|\bgh[pousr]_[A-Za-z0-9]{20,}|"
                        r"\bAKIA[A-Z0-9]{16}\b|\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{8,}|"
                        r"""(?ix: \b(?:api[_-]?key|access[_-]?token|password|client[_-]?secret)
                             ["']?\s*[:=]\s*["'][^"'\n]{12,}["']))""")


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else _stream_hash(stream)


def _stream_hash(stream):
    sha = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        sha.update(block)
    return sha.hexdigest()


def publish_once(path, data, sha):
    """Expose the validated temporary inode only if the destination is absent."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    tmp = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if file_hash(tmp) != sha:
            raise MemoryError("Snapshot staging SHA mismatch")
        os.link(tmp, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        tmp.unlink(missing_ok=True)


class EvidenceStore:
    def __init__(self, memory):
        self.memory = memory
        self.home = memory.home / "cas"
        self.objects = self.home / "objects" / "sha256"
        self.recovered = self.home / "restored.json"

    def limits(self):
        policy = self.home / "policy.json"
        if policy.resolve() != policy:
            raise MemoryError("CAS storage policy traverses a symlink")
        values = read_json(policy) if policy.exists() else {"max_object_bytes": 8 * 1024**2, "max_total_bytes": 256 * 1024**2}
        if (not isinstance(values, dict) or set(values) != {"max_object_bytes", "max_total_bytes"}
                or any(type(n) is not int or n <= 0 for n in values.values())
                or values["max_object_bytes"] > min(values["max_total_bytes"], 64 * 1024**2)):
            raise MemoryError("Invalid CAS storage policy")
        return values

    def path(self, sha):
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise MemoryError("Invalid CAS address")
        target = self.objects / sha[:2] / sha
        if target.resolve() != target:
            raise MemoryError("CAS path traverses a symlink")
        return target

    def stats(self):
        objects = [p for p in self.objects.glob("*/*") if SHA.fullmatch(p.name) and p.is_file()]
        pending = list(self.home.rglob(".pending-*"))
        return {"objects": len(objects), "object_bytes": sum(p.stat().st_size for p in objects),
                "pending_files": len(pending), "pending_bytes": sum(p.stat().st_size for p in pending if p.is_file()),
                **self.limits()}

    def eligible(self, name):
        path = self.memory.local(name)
        for variant in (Path(name), path.relative_to(self.memory.root)):
            if variant.suffix.lower() not in TEXT or any(PRIVATE_PART.match(p) for p in variant.parts):
                raise MemoryError(f"Evidence excluded from CAS by storage policy: {name}")
        return path

    def inspect_metadata(self, ref, item):
        if (not isinstance(ref, dict) or set(ref) != {"path", "sha256", "size", "provenance"}
                or ref["path"] != item["path"] or ref["sha256"] != item["sha256"]
                or type(ref["size"]) is not int or not 0 <= ref["size"] <= 64 * 1024**2
                or not isinstance(ref["provenance"], dict)
                or set(ref["provenance"]) != {"kind", "source"}
                or ref["provenance"]["kind"] not in {"working_tree", "archive", "reconstruction", "git"}
                or not isinstance(ref["provenance"]["source"], str) or not ref["provenance"]["source"]
                or SECRET.search(ref["provenance"]["source"]) or CREDENTIAL.search(ref["provenance"]["source"])):
            raise MemoryError("Invalid CAS evidence metadata")
        self.path(item["sha256"])

    def index(self):
        if self.recovered.resolve() != self.recovered:
            raise MemoryError("Recovery index traverses a symlink")
        if not self.recovered.exists():
            return {}
        record = read_json(self.recovered)
        if (not isinstance(record, dict) or set(record) != {"version", "entries"}
                or record["version"] != 1 or not isinstance(record["entries"], list)):
            raise MemoryError("Invalid CAS recovery index")
        result = {}
        for ref in record["entries"]:
            self.inspect_metadata(ref, ref)
            self.memory.local(ref["path"])
            key = ref["path"], ref["sha256"]
            if key in result:
                raise MemoryError("Duplicate CAS recovery mapping")
            result[key] = ref
        return result

    def read(self, ref):
        path = self.path(ref["sha256"])
        if not path.is_file() or path.stat().st_size != ref["size"]:
            raise MemoryError("CAS object missing or size mismatch")
        with path.open("rb") as stream:
            data = stream.read(ref["size"] + 1)
        if len(data) != ref["size"] or digest(data) != ref["sha256"]:
            raise MemoryError("CAS object SHA mismatch")
        return data

    def store(self, item, data, provenance):
        self.eligible(item["path"])
        sha = digest(data)
        if item.get("sha256") and item["sha256"] != sha:
            raise MemoryError(f"Evidence SHA changed: {item['path']}")
        ref = {"path": item["path"], "sha256": sha, "size": len(data), "provenance": provenance}
        self.inspect_metadata(ref, ref)
        limits = self.limits()
        if len(data) > limits["max_object_bytes"]:
            raise MemoryError("CAS per-object size limit exceeded")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise MemoryError("CAS only accepts UTF-8 evidence") from exc
        if "\0" in text or SECRET.search(text) or CREDENTIAL.search(text):
            raise MemoryError(f"Sensitive or binary evidence rejected by CAS: {item['path']}")
        path = self.path(sha)
        if not path.exists():
            size = self.stats()
            if size["object_bytes"] + size["pending_bytes"] + len(data) > limits["max_total_bytes"]:
                raise MemoryError("CAS storage quota exceeded")
            try:
                publish_once(path, data, sha)
            except FileExistsError:
                pass  # Another publisher placed the same address; verify it below.
        self.read(ref)
        return ref

    def capture(self, item):
        path = self.eligible(item["path"])
        limit = self.limits()["max_object_bytes"]
        def identity(stat):
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        with path.open("rb") as stream:
            before = identity(os.fstat(stream.fileno()))
            if before[2] > limit:
                raise MemoryError("CAS per-object size limit exceeded")
            data = stream.read(limit + 1)
            if (identity(os.fstat(stream.fileno())) != before or identity(path.stat()) != before
                    or len(data) != before[2]):
                raise MemoryError(f"Evidence changed during capture: {item['path']}")
        return self.store(item, data, {"kind": "working_tree", "source": item["path"]})

    def recover(self, candidates):
        """Candidates are (canonical evidence item, verified bytes, provenance)."""
        with self.memory.lock():
            index = self.index()
            historical = set()
            for task in self.memory.tasks.glob("PM-*"):
                for path in self.memory.revisions(task.name):
                    historical.update((it["path"], it["sha256"]) for it in read_json(path)["evidence"])
            for item, data, provenance in candidates:
                key = item["path"], item["sha256"]
                if key not in historical:
                    raise MemoryError("Recovery requires an exact canonical historical reference")
                if key not in index:
                    index[key] = self.store(item, data, provenance)
                else:
                    self.read(index[key])
            if index:
                atomic_write(self.recovered, encoded({"version": 1, "entries": [index[k] for k in sorted(index)]}))
            return index
