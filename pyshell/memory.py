
"""Real process memory from /proc, plus a toy heap with placement and coalescing."""
import threading

PLACEMENTS = ("first", "best", "worst")


def proc_memory(pid):
    """(rss_kb, vsz_kb) from /proc/<pid>/status, or None if the process is gone."""
    try:
        with open(f"/proc/{pid}/status") as f:
            fields = dict(line.split(":", 1) for line in f)
        return (int(fields["VmRSS"].split()[0]), int(fields["VmSize"].split()[0]))
    except (OSError, KeyError, ValueError):
        return None


class Heap:
    """Allocator over a real bytearray that caches captured job output.

    self.blocks is an address-ordered list of [offset, size, tag]; tag None
    means free. self.lock guards blocks, arena and owners.
    """

    def __init__(self, size=4096, align=16):
        self.size, self.align = size, align
        self.arena = bytearray(size)
        self.blocks = [[0, size, None]]
        self.owners = {}                 
        self.placement = "first"
        self.evictions = 0
        self.lock = threading.RLock()

    def malloc(self, n, tag):
        n = (max(n, 1) + self.align - 1) // self.align * self.align
        with self.lock:
            holes = [b for b in self.blocks if b[2] is None and b[1] >= n]
            if not holes:
                return None
            if self.placement == "first":
                block = holes[0]
            elif self.placement == "best":
                block = min(holes, key=lambda b: b[1])
            else:
                block = max(holes, key=lambda b: b[1])
            i = self.blocks.index(block)
            if block[1] > n:              # split
                self.blocks.insert(i + 1, [block[0] + n, block[1] - n, None])
            block[1], block[2] = n, tag
            return block[0]

    def free(self, tag):
        with self.lock:
            for block in self.blocks:
                if block[2] == tag:
                    block[2] = None
            merged = []
            for block in self.blocks:     # coalesce neighbouring holes
                if merged and merged[-1][2] is None and block[2] is None:
                    merged[-1][1] += block[1]
                else:
                    merged.append(block)
            self.blocks = merged
            self.owners.pop(tag, None)

    def store(self, tag, data):
        """Cache bytes under tag, evicting the oldest entries until they fit."""
        data = data[-self.size // 2:]     
        with self.lock:
            self.free(tag)
            while (offset := self.malloc(len(data), tag)) is None:
                if not self.owners:
                    return False
                self.free(next(iter(self.owners)))
                self.evictions += 1
            self.arena[offset:offset + len(data)] = data
            self.owners[tag] = len(data)
            return True

    def load(self, tag):
        with self.lock:
            for offset, _, owner in self.blocks:
                if owner == tag:
                    return bytes(self.arena[offset:offset + self.owners[tag]])
            return None

    def report(self):
        with self.lock:
            holes = [b[1] for b in self.blocks if b[2] is None]
            free = sum(holes)
            frag = 1 - max(holes) / free if free else 0.0
            lines = [f"heap {self.size} B  policy={self.placement}-fit  "
                     f"used={self.size - free}  free={free}  holes={len(holes)}  "
                     f"ext.frag={frag:.0%}  evictions={self.evictions}"]
            lines += [f"  @{o:<5} {s:>5} B  {t or '<free>'}" for o, s, t in self.blocks]
            return "\n".join(lines)
