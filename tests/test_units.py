
import os
import tempfile
import unittest

from pyshell.memory import Heap
from pyshell.toyfs import BLOCK, FSError, ToyFS


class HeapTest(unittest.TestCase):
    def test_coalesce(self):
        h = Heap(256)
        for t in "abc":
            h.malloc(32, t)
        h.free("a")
        h.free("c")
        h.free("b")
        self.assertEqual(h.blocks, [[0, 256, None]])

    def test_placement(self):
        # holes: 64 B at 0, 32 B at 80, large tail at 128
        for policy, expected in (("first", 0), ("best", 80), ("worst", 128)):
            h = Heap(512)
            for size, tag in ((64, "a"), (16, "b"), (32, "c"), (16, "d")):
                h.malloc(size, tag)
            h.free("a")
            h.free("c")
            h.placement = policy
            self.assertEqual(h.malloc(32, "x"), expected, policy)

    def test_eviction(self):
        h = Heap(128)
        for i in range(5):
            self.assertTrue(h.store(str(i), bytes([i]) * 48))
        self.assertEqual(h.load("4"), bytes([4]) * 48)
        self.assertIsNone(h.load("0"))


class FSTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "d")
        self.fs = ToyFS(self.path)

    def tearDown(self):
        self.fs.close()
        self.tmp.cleanup()

    def test_persists(self):
        data = os.urandom(BLOCK * 3 + 7)
        self.fs.mkdir("/a")
        self.fs.write("/a/f", data)
        self.fs.close()
        self.fs = ToyFS(self.path)
        self.assertEqual(self.fs.read("/a/f"), data)

    def test_full_disk_keeps_old_data(self):
        self.fs.write("/f", b"old")
        with self.assertRaises(FSError):
            self.fs.write("/f", bytes(BLOCK * 300))
        self.assertEqual(self.fs.read("/f"), b"old")


if __name__ == "__main__":
    unittest.main()
