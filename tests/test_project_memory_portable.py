"""Synthetic isolation, identity, tampering and bilateral exchange checks."""
import copy
from pathlib import Path
import tempfile
import unittest

from tools.project_memory import Memory, MemoryError, encoded, read_json
from tools.project_memory_portable import (SCHEMAS, validate, init, adopt, identity, handoff,
                                           receive, check_handoff, publish, safe)


class PortableMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="portable-pm-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.a, self.b = Memory(self.root / "a"), Memory(self.root / "b")
        self.pa, self.pb = init(self.a, "A"), init(self.b, "B")
        self.task = self.a.save(self.a.template("Synthetic integration", "synthetic", "2026-12-04"), 0)
        self.c = self.root / "contract.json"
        self.c.write_bytes(encoded(dict(schema_version=1, kind="integration.contract", contract_id="a-b",
            contract_version="1.0.0", api_version="v1", api_endpoint="/v1/telegram-chat", status="proposed", agreement_basis="Synthetic only",
            architecture=["Text bridge"], compatibility=["Preserve v1"], security=["No tools"], acceptance=["Mock roundtrip"])))
        self.state = self.root / "state.json"
        self.state.write_bytes(encoded(dict(api=dict(version="v1", endpoint="/v1/telegram-chat", implementation_version=None,
            verification="synthetic"), architecture=["Text bridge"], compatibility=["Preserve v1"],
            known_issues=["Remote not checked"], integration_tests=[dict(name="Remote", result="not_run", scope="No network", evidence=[])],
            next_step=dict(text="Review on B", agreement="proposed", basis="Synthetic"),
            safety=dict(production_allowed=False, restrictions=["No production changes"])) ))

    def packet(self):
        return handoff(self.a, self.task["task_id"], self.state, self.c, "B", self.pb["project_id"])

    def test_identity_is_unique_idempotent_and_non_destructive(self):
        self.assertNotEqual(self.pa["project_id"], self.pb["project_id"])
        self.assertEqual(self.pa, init(self.a, "A"))
        with self.assertRaises(MemoryError):
            init(self.a, "Other")
        legacy = Memory(self.root / "legacy")
        r = legacy.save(legacy.template("Legacy", "legacy", "2026-12-04"), 0)
        before = legacy.local(legacy.ref(r)).read_bytes()
        with self.assertRaises(MemoryError):
            init(legacy, "Legacy")
        adopt(legacy, "Legacy")
        self.assertEqual(before, legacy.local(legacy.ref(r)).read_bytes())

    def test_bilateral_receive_does_not_merge_and_is_idempotent(self):
        data = self.packet()
        path = self.root / "transfer.json"
        path.write_bytes(encoded(data))
        first = receive(self.b, path, self.c, self.pa["project_id"])
        self.assertEqual(first, receive(self.b, path, self.c, self.pa["project_id"]))
        self.assertEqual([], self.b.all())
        self.assertTrue(first["review_required"])
        data["known_issues"] = ["Changed"]
        path.write_bytes(encoded(data))
        with self.assertRaises(MemoryError):
            receive(self.b, path, self.c, self.pa["project_id"])

    def test_wrong_project_recipient_contract_and_version_fail_closed(self):
        original = self.packet()
        for field in ("source", "target", "contract", "api", "schema_version", "extra"):
            data = copy.deepcopy(original)
            if field == "source":
                data[field]["project_id"] = self.pb["project_id"]
            elif field == "target":
                data[field]["project_id"] = self.pa["project_id"]
            elif field == "contract":
                data[field]["contract_version"] = "2.0.0"
            elif field == "api":
                data[field]["endpoint"] = "/v2/incompatible"
            else:
                data[field] = 2
            path = self.root / "transfer.json"
            path.write_bytes(encoded(data))
            with self.assertRaises(MemoryError, msg=field):
                receive(self.b, path, self.c, self.pa["project_id"])

    def test_security_and_unproven_results_rejected(self):
        for value in ("C:/Users/example/file", "../runtime", "Bearer abc", "\\\\server\\share"):
            if value == "../runtime":
                data = self.packet()
                data["integration_tests"][0].update(result="passed", evidence=[dict(path=value, sha256="a" * 64)])
                with self.assertRaises(MemoryError):
                    check_handoff(data, self.c, self.pa["project_id"])
            else:
                with self.assertRaises(MemoryError):
                    safe({"value": value})
        for modification in ("production", "test", "boolean_version"):
            data = self.packet()
            if modification == "production":
                data["safety"]["production_allowed"] = True
            elif modification == "test":
                data["integration_tests"][0]["result"] = "passed"
            else:
                data["schema_version"] = True
            with self.assertRaises(MemoryError):
                check_handoff(data, self.c, self.pa["project_id"])


if __name__ == "__main__":
    unittest.main()
