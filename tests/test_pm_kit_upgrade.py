from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.pm_kit_upgrade import Upgrade
from tools.project_memory import Memory, MemoryError, atomic_write, digest, encoded
from tools.project_memory_portable import init


class KitUpgradeTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.base = Path(area.name)
        self.root = self.base/"project"
        self.kit = self.base/"kit"
        self.name = "tools/project_memory.py"
        self.new = "tools/evidence_cas.py"
        self.old = b"# 1.0.0\n"
        self.current = b"# 1.1.0\n"
        for name in (self.name,self.new):
            atomic_write(self.kit/"payload"/name,self.current)

    def package(self, kind):
        atomic_write(self.kit/"MANIFEST.json",encoded({"format":1,"version":"1.1.0","kind":kind,
            "files":{self.name:{"sha256":digest(self.current),"previous_sha256":digest(self.old) if kind=="update" else None},
                     self.new:{"sha256":digest(self.current),"previous_sha256":None}}}))
        return Upgrade(self.kit,self.root)

    def legacy(self):
        atomic_write(self.root/self.name,self.old)
        memory=Memory(self.root)
        identity=init(memory,"Isolated")
        row=memory.template("Revision","legacy","2026-12-05")
        memory.save(row,0)
        return memory,identity

    def test_clean_install_and_idempotence(self):
        install=self.package("full")
        self.assertEqual(install.check()["status"],"compatible")
        self.assertEqual(install.apply()["status"],"installed")
        init(install.memory,"New project")
        self.assertEqual(install.apply()["status"],"already_installed")

    def test_update_preserves_revisions_identity_and_rollback(self):
        memory,identity=self.legacy()
        task=memory.all()[0]
        original={p:p.read_bytes() for p in (memory.tasks/task["task_id"]).glob("*.json")}
        identity_file=self.root/"docs/project-identity.json"
        original[identity_file]=identity_file.read_bytes()
        update=self.package("update")
        self.assertEqual(update.check()["status"],"compatible")
        self.assertEqual(update.apply()["status"],"installed")
        self.assertEqual(update.apply()["status"],"already_installed")
        self.assertEqual(update.rollback()["status"],"rolled_back")
        self.assertEqual((self.root/self.name).read_bytes(),self.old)
        self.assertFalse((self.root/self.new).exists())
        self.assertEqual({p:p.read_bytes() for p in original},original)
        self.assertEqual(init(memory,"Isolated"),identity)
        self.assertEqual(update.apply()["status"],"installed")

    def test_failure_after_partial_install_restores_original(self):
        self.legacy()
        update=self.package("update")
        def faulty(path,data):
            if path == update.root/self.name and data == self.current:
                raise PermissionError("fixture")
            return atomic_write(path,data)
        with patch("tools.pm_kit_upgrade.atomic_write",side_effect=faulty), self.assertRaises(PermissionError):
            update.apply()
        self.assertEqual((self.root/self.name).read_bytes(),self.old)
        self.assertFalse((self.root/self.new).exists())
        self.assertEqual(update.state()["status"],"rolled_back")

    def test_conflicting_file_payload_or_post_install_edit(self):
        self.legacy()
        update=self.package("update")
        (self.root/self.name).write_bytes(b"local")
        with self.assertRaisesRegex(MemoryError,"Compatibility conflict"):
            update.apply()
        (self.root/self.name).write_bytes(self.old)
        update.apply()
        (self.root/self.name).write_bytes(b"new local")
        with self.assertRaisesRegex(MemoryError,"local edit"):
            update.rollback()
        (self.kit/"payload"/self.name).write_bytes(b"tampered")
        with self.assertRaisesRegex(MemoryError,"SHA mismatch"):
            Upgrade(self.kit,self.root)
