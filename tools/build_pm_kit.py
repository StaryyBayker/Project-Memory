"""Build neutral Portable 1.1.0 packages using the published 1.0.0 baseline."""
import argparse
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

if __package__ in {None, ""}:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from tools.pm_kit_upgrade import TESTS, TOOLS, VERSION, allowed
from tools.project_memory import atomic_write, digest, encoded

CORE = {
    *(f"tools/{stem}.py" for stem in TOOLS),
    *(f"tests/test_{stem}.py" for stem in TESTS),
    "docs/project-memory/contract.md", "docs/project-memory/PORTABLE.md",
}
SUPPORT = {
    "tools/__init__.py", "tests/__init__.py", "docs/project-memory/task.schema.json",
    "docs/model-router/catalog.json", "docs/model-router/client.json",
    "docs/model-router/client.test-fixture.json", "docs/model-router/example.json",
    "docs/model-router/run-example.json", "docs/development-analytics/event.schema.json",
    *(f"docs/project-memory-portable/schemas/{stem}.schema.json" for stem in ("contract", "handoff", "project", "state")),
}
CHANGELOG = """# Project Memory Portable 1.1.0

- Добавлены проверяемые снимки по SHA-256, дедупликация, лимиты и точное восстановление.
- Совместимые старые ревизии читаются без миграции. Для восстановленных байтов предусмотрен отдельный индекс.
- Context и search работают без записи. При недоступном, повреждённом или устаревшем кэше используется FTS5 в памяти.
- Reindex публикует отдельную проверяемую SQLite-базу под writer lock.
- Валидаторы PM, Router и Analytics проверяют CAS и различают дрейф, отсутствие и повреждение.
- Добавлены проверка совместимости, backup управляемых компонентов, идемпотентное обновление и откат.
"""


def build(root, baseline, destination, kinds=("full", "update")):
    with ZipFile(baseline) as archive:
        names = set(archive.namelist())
        old = {name:archive.read(name) for name in CORE|SUPPORT if name in names}
    # CLI and tests need a neutral catalogue in the full installation. The
    # update leaves the recipient's catalogue, client, schemas and examples.
    full_support = {name:old[name] for name in SUPPORT}
    files = {name:(root/name).read_bytes() for name in CORE}
    for kind in kinds:
        payload = files|full_support if kind == "full" else files
        assert all(allowed(name) for name in payload)
        info = {name:{"sha256":digest(data),"previous_sha256":digest(old[name]) if kind=="update" and name in old else None}
                for name,data in payload.items()}
        readme = (root/"docs/project-memory/PORTABLE.md").read_bytes()
        manifest = {"format":1,"version":VERSION,"kind":kind,"from_version":"1.0.0" if kind=="update" else None,
                    "files":info,"release_files":{}}
        meta = {"README.md":readme,"CHANGELOG.md":CHANGELOG.encode(),
                "pm_kit_upgrade.py":files["tools/pm_kit_upgrade.py"]}
        if kind == "full":
            documentation = root / "docs/project-memory"
            meta["README.md"] = (documentation / "PORTABLE-START-HERE.md").read_bytes()
            meta["AGENT-SETUP.md"] = (documentation / "PORTABLE-AGENT-SETUP.md").read_bytes()
            meta["CHANGELOG.md"] += (
                "- Руководства полного комплекта дополнены установкой с нуля, подключением ИИ-агента и переносом проекта.\n"
            ).encode("utf-8")
        manifest["release_files"] = {name:digest(blob) for name,blob in meta.items()}
        entries = {**meta,"MANIFEST.json":encoded(manifest),**{f"payload/{p}":b for p,b in payload.items()}}
        suffix = "-update-from-1.0.0" if kind=="update" else ""
        path = destination/f"project-memory-portable-{VERSION}{suffix}.zip"
        # Stage a complete ZIP, then publish the archive and its checksum.
        import io
        buffer = io.BytesIO()
        with ZipFile(buffer,"w",compression=ZIP_DEFLATED) as z:
            for name,data in sorted(entries.items()):
                entry = ZipInfo(name,(2026,12,5,0,0,0))
                entry.compress_type = ZIP_DEFLATED
                z.writestr(entry,data)
        blob = buffer.getvalue()
        atomic_write(path,blob)
        atomic_write(path.with_suffix(".zip.sha256"),f"{digest(blob)}  {path.name}\n".encode())
        print(path.name,digest(blob))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline",type=Path,required=True)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--kind", choices=("full", "update"))
    args = parser.parse_args()
    build(Path(__file__).resolve().parents[1],args.baseline,args.out,
          (args.kind,) if args.kind else ("full", "update"))
