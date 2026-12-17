
"""A small block file system stored in one disk-image file.

Layout: block 0 = superblock, blocks 1..16 = inode table (JSON),
blocks 17.. = file data (indexed allocation, one block list per inode).
The image is replaced atomically on every change, so a crash leaves the
old version or the new one, never half of each.
"""
import fcntl
import json
import os
import struct
import threading

BLOCK = 1024
NBLOCKS = 256
META_BLOCKS = 16
DATA_START = 1 + META_BLOCKS
MAGIC = b"PYFS1"


class FSError(Exception):
    pass


class ToyFS:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()          
        self._lockfile = open(path + ".lock", "w")
        try:
            fcntl.flock(self._lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._lockfile.close()
            raise FSError("disk image is in use by another pysh")
        if os.path.exists(path):
            self._load()
        else:
            self.image = bytearray(BLOCK * NBLOCKS)
            self.inodes = {"/": {"type": "dir"}}
            self._sync()

    def close(self):
        self._lockfile.close()

    def _load(self):
        with open(self.path, "rb") as f:
            self.image = bytearray(f.read())
        if len(self.image) != BLOCK * NBLOCKS or self.image[:5] != MAGIC:
            raise FSError(f"{self.path} is not a pysh disk image")
        length = struct.unpack_from("<I", self.image, 5)[0]
        self.inodes = json.loads(self.image[BLOCK:BLOCK + length])

    def _sync(self):
        meta = json.dumps(self.inodes).encode()
        if len(meta) > META_BLOCKS * BLOCK:
            raise FSError("inode table full")
        self.image[:9] = MAGIC + struct.pack("<I", len(meta))
        self.image[BLOCK:BLOCK + len(meta)] = meta
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(self.image)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    @staticmethod
    def _norm(path):
        return os.path.normpath("/" + path.lstrip("/"))

    def _parent_ok(self, path):
        if self.inodes.get(os.path.dirname(path), {}).get("type") != "dir":
            raise FSError(f"no such directory: {os.path.dirname(path)}")

    def _used_blocks(self):
        return {b for n in self.inodes.values() for b in n.get("blocks", [])}

    def exists(self, path):
        with self.lock:
            return self._norm(path) in self.inodes

    def mkdir(self, path):
        path = self._norm(path)
        with self.lock:
            if path in self.inodes:
                raise FSError(f"exists: {path}")
            self._parent_ok(path)
            self.inodes[path] = {"type": "dir"}
            try:
                self._sync()
            except FSError:
                del self.inodes[path]
                raise

    def write(self, path, data):
        path = self._norm(path)
        with self.lock:
            self._parent_ok(path)
            old = self.inodes.get(path)
            if old and old["type"] == "dir":
                raise FSError(f"is a directory: {path}")
            used = self._used_blocks()
            free = [b for b in range(DATA_START, NBLOCKS) if b not in used]
            need = (len(data) + BLOCK - 1) // BLOCK
            if need > len(free):
                raise FSError("disk full")
            blocks = free[:need]            
            for i, b in enumerate(blocks):
                chunk = data[i * BLOCK:(i + 1) * BLOCK]
                self.image[b * BLOCK:(b + 1) * BLOCK] = chunk.ljust(BLOCK, b"\0")
            self.inodes[path] = {"type": "file", "size": len(data), "blocks": blocks}
            try:
                self._sync()
            except FSError:
                if old:
                    self.inodes[path] = old
                else:
                    del self.inodes[path]
                raise

    def read(self, path):
        path = self._norm(path)
        with self.lock:
            node = self.inodes.get(path)
            if not node or node["type"] != "file":
                raise FSError(f"no such file: {path}")
            raw = b"".join(bytes(self.image[b * BLOCK:(b + 1) * BLOCK])
                           for b in node["blocks"])
            return raw[:node["size"]]

    def append_line(self, path, line, keep=100):
        """Append a line, keeping only the newest `keep` lines."""
        with self.lock:
            old = self.read(path) if self.exists(path) else b""
            lines = old.splitlines(keepends=True) + [line.encode() + b"\n"]
            self.write(path, b"".join(lines[-keep:]))

    def remove(self, path):
        path = self._norm(path)
        with self.lock:
            if path == "/" or path not in self.inodes:
                raise FSError(f"cannot remove: {path}")
            if any(os.path.dirname(p) == path for p in self.inodes if p != "/"):
                raise FSError(f"directory not empty: {path}")
            del self.inodes[path]
            self._sync()

    def listdir(self, path="/"):
        path = self._norm(path)
        with self.lock:
            node = self.inodes.get(path)
            if not node:
                raise FSError(f"no such path: {path}")
            names = [path] if node["type"] == "file" else sorted(
                p for p in self.inodes if p != "/" and os.path.dirname(p) == path)
            return [(os.path.basename(p), self.inodes[p]["type"],
                     self.inodes[p].get("size", 0)) for p in names]

    def stat(self):
        with self.lock:
            used = len(self._used_blocks())
            total = NBLOCKS - DATA_START
            kinds = [n["type"] for n in self.inodes.values()]
            return {"files": kinds.count("file"), "dirs": kinds.count("dir"),
                    "used": used, "total": total, "free": total - used}
