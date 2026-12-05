import errno
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tools.evidence_cas import NAMESPACE
from tools.project_memory import Memory, MemoryError, ROOT, atomic_write, digest, encoded


class EvidenceStoreTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.memory = Memory(self.root)
        self.input = self.root / "sample.txt"
        self.raw = b"\xef\xbb\xbfexact\r\n"
        self.input.write_bytes(self.raw)

    def record(self, name="one", path="sample.txt"):
        row = self.memory.template(name, name, "2026-12-05")
        row["evidence"] = [{"id":"E1","path":path,"sha256":None,"kind":"report","note":"Fixture"}]
        return row

    def test_exact_restore_dedup_and_read_only(self):
        first = self.memory.save(self.record(), 0)
        self.memory.save(self.record("two"), 0)
        self.assertEqual(self.memory.cas.stats()["objects"], 1)
        self.input.write_bytes(b"edited")
        self.assertTrue(self.memory.validate()["preserved"])
        self.input.unlink()
        with patch.object(self.memory,"lock",side_effect=AssertionError), patch("tools.project_memory.atomic_write",side_effect=AssertionError):
            self.assertTrue(self.memory.search("one"))
            self.assertTrue(self.memory.context("one")["recent"])
            self.assertTrue(self.memory.validate()["preserved"])
        self.memory.restore_evidence(first["task_id"],1,"E1","restored.txt")
        self.assertEqual((self.root/"restored.txt").read_bytes(), self.raw)
        with self.assertRaises(MemoryError):
            self.memory.restore_evidence(first["task_id"],1,"E1","restored.txt")

    def test_corruption_enospc_access_and_changed_input_fail_closed(self):
        for error in (OSError(errno.ENOSPC,"disk full"),PermissionError("denied")):
            row=self.record()
            with patch("tools.evidence_cas.os.link",side_effect=error), self.assertRaises(OSError):
                self.memory.save(row,0)
            self.assertEqual(self.memory.revisions(row["task_id"]),[])
            self.assertEqual(self.memory.cas.stats()["pending_files"],0)
        source = self.input
        # Mutate immediately after opening the original handle's first stat.
        original_stat = self.input.stat()
        import os
        fstat = os.fstat
        def mutate(fd):
            value = fstat(fd)
            if (value.st_dev,value.st_ino)==(original_stat.st_dev,original_stat.st_ino) and source.read_bytes()==self.raw:
                source.write_bytes(b"changed while reading")
            return value
        with patch("tools.evidence_cas.os.fstat",side_effect=mutate), self.assertRaisesRegex(MemoryError,"changed during"):
            self.memory.save(self.record(),0)
        saved=self.memory.save(self.record(),0)
        ref=saved["extensions"][NAMESPACE]["E1"]
        self.memory.cas.path(ref["sha256"]).write_bytes(b"x"*ref["size"])
        self.assertTrue(any("damaged" in e for e in self.memory.validate()["errors"]))
        with self.assertRaises(MemoryError):
            self.memory.save(saved,1)
        self.assertEqual(len(self.memory.revisions(saved["task_id"])),1)

    def test_legacy_recovery_and_quota(self):
        row=self.record()
        row["revision"]=1
        item=row["evidence"][0]
        item["sha256"]=digest(self.raw)
        original=encoded(row)
        path=self.root/self.memory.ref(row)
        atomic_write(path,original)
        self.input.unlink()
        self.assertTrue(self.memory.validate()["warnings"])
        self.memory.cas.recover([(item,self.raw,{"kind":"archive","source":"fixture.zip#sample.txt"})])
        self.assertEqual(path.read_bytes(),original)
        self.assertTrue(self.memory.validate()["preserved"])
        self.assertFalse(self.memory.validate()["warnings"])
        self.memory.save(row,1)
        atomic_write(self.memory.cas.home/"policy.json",encoded({"max_object_bytes":16,"max_total_bytes":16}))
        (self.root/"new.txt").write_bytes(b"abcdefghijklmnop")
        with self.assertRaisesRegex(MemoryError,"quota"):
            self.memory.save(self.record("new","new.txt"),0)
        self.assertEqual(self.memory.cas.stats()["objects"],1)

    def test_parallel_and_interrupted_publish(self):
        (self.root/"other.txt").write_bytes(b"other")
        def save(row):
            for attempt in range(100):
                try:
                    return self.memory.save(row,0)
                except MemoryError as exc:
                    if "writer is active" not in str(exc):
                        raise
                    time.sleep(.005)
            self.fail("writer never became available")
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows=list(pool.map(save,[self.record(str(i),"other.txt" if i%2 else "sample.txt") for i in range(8)]))
        self.assertEqual(len(self.memory.all()),8)
        self.assertEqual(self.memory.cas.stats()["objects"],2)
        child = """
import os
from pathlib import Path
from unittest.mock import patch
from tools.project_memory import Memory
memory = Memory(Path(__import__('sys').argv[1]))
row = memory.template('interrupted', 'interrupted', '2026-12-05')
row['evidence'] = [{'id':'E1','path':'crash.txt','kind':'report','note':'fixture','sha256':None}]
with patch('tools.evidence_cas.os.link', side_effect=lambda *a: os._exit(47)):
    memory.save(row, 0)
"""
        (self.root/"crash.txt").write_bytes(b"unique")
        result=subprocess.run([sys.executable,"-B","-c",child,str(self.root)],cwd=ROOT)
        self.assertEqual(result.returncode,47)
        self.assertEqual(self.memory.cas.stats()["pending_files"],1)
        self.assertEqual(len(self.memory.all()),8)
        self.assertEqual(self.memory.cas.stats()["objects"],2)
        self.memory.save(self.record("crash","crash.txt"),0)
        with self.assertRaisesRegex(MemoryError,"Revision conflict"):
            self.memory.save(rows[0],0)
        self.assertEqual(len(self.memory.all()),9)

    def test_excluded_files_and_sensitive_content(self):
        (self.root/"auth.txt").write_bytes(b"any")
        with self.assertRaisesRegex(MemoryError,"excluded"):
            self.memory.save(self.record("auth","auth.txt"),0)
        self.input.write_text("Bearer "+"a"*30,encoding="utf-8")
        with self.assertRaisesRegex(MemoryError,"Sensitive"):
            self.memory.save(self.record(),0)
        self.assertEqual(self.memory.cas.stats()["objects"],0)
