
"""CPU scheduling (FCFS / RR / priority) run by a producer-consumer pipeline.

  JobQueue --> dispatcher --> ready buffer --> workers --> done buffer --> logger
     ^                                            |
     +--------------- RR: quantum expired --------+
"""
import collections
import signal
import threading
import time

POLICIES = ("fcfs", "rr", "priority")


class JobQueue:
    """The shared job queue. self.cond (a lock + condition) guards self.items."""

    def __init__(self):
        self.cond = threading.Condition()
        self.items = []

    def push(self, job):
        with self.cond:
            self.items.append(job)
            self.cond.notify_all()

    def remove(self, job):
        with self.cond:
            if job in self.items:
                self.items.remove(job)

    def pop(self, policy, stop):
        """Block until a job is available; None once stop is set."""
        with self.cond:
            while not stop.is_set():
                if self.items:
                    if policy == "priority":      
                        job = min(self.items, key=lambda j: (j.priority, j.jid))
                    elif policy == "fcfs":
                        job = min(self.items, key=lambda j: j.jid)
                    else:                         
                        job = self.items[0]
                    self.items.remove(job)
                    return job
                self.cond.wait(0.05)
            return None

    def __len__(self):
        with self.cond:
            return len(self.items)


class BoundedBuffer:
    """Classic bounded producer-consumer buffer."""

    def __init__(self, capacity):
        self.capacity = capacity
        self.items = collections.deque()
        lock = threading.Lock()
        self.not_empty = threading.Condition(lock)
        self.not_full = threading.Condition(lock)

    def put(self, item):
        with self.not_full:
            while len(self.items) >= self.capacity:
                self.not_full.wait()
            self.items.append(item)
            self.not_empty.notify()

    def get(self):
        with self.not_empty:
            while not self.items:
                self.not_empty.wait()
            item = self.items.popleft()
            self.not_full.notify()
            return item


class Scheduler:
    def __init__(self, table, on_complete):
        self.table = table
        self.queue = JobQueue()
        self.on_complete = on_complete    
        self.policy = "fcfs"
        self.quantum = 0.5

    def run(self, workers=1):
        """Run every queued job; returns (rows, timeline). Main thread only."""
        total = len(self.queue)
        if total == 0:
            return [], []
        policy, quantum = self.policy, self.quantum
        start = time.monotonic()
        stop, finished = threading.Event(), threading.Event()
        slots = threading.Semaphore(workers)      # idle workers
        ready, done = BoundedBuffer(workers), BoundedBuffer(workers)
        stats_lock = threading.Lock()             # guards the four below
        ran = collections.defaultdict(float)
        first, timeline, rows = {}, [], []

        def dispatcher():
            # Waits for an idle worker BEFORE choosing, so the policy is
            # applied to the newest queue contents.
            while not stop.is_set():
                if not slots.acquire(timeout=0.05):
                    continue
                job = self.queue.pop(policy, stop)
                if job is None:
                    break
                ready.put(job)
            for _ in range(workers):
                ready.put(None)

        def worker(number):
            while (job := ready.get()) is not None:
                began = time.monotonic()
                with self.table.lock:
                    if job.state != "Done":
                        job.state = "Running"
                        job.started = True
                        self.table.signal_job(job, signal.SIGCONT)
                limit = began + quantum if policy == "rr" else float("inf")
                while not job.done.is_set() and not stop.is_set():
                    left = limit - time.monotonic()
                    if left <= 0:
                        break
                    job.done.wait(min(left, 0.05))
                with self.table.lock:
                    if not job.done.is_set():
                        self.table.signal_job(job, signal.SIGSTOP)
                        if job.state != "Done":
                            job.state = "Queued"
                ended = job.finished if job.done.is_set() else time.monotonic()
                with stats_lock:
                    first.setdefault(job.jid, began - start)
                    ran[job.jid] += max(0.0, ended - began)
                    timeline.append((number, job.jid, began - start, ended - start))
                if job.done.is_set():
                    done.put(job)
                else:
                    self.queue.push(job)     
                slots.release()

        def logger():
            count = 0
            while (job := done.get()) is not None:
                
                turnaround = job.finished - start
                with stats_lock:
                    row = {
                        "jid": job.jid, "cmd": job.cmd, "priority": job.priority,
                        "status": job.status, "response": first[job.jid],
                        "run": ran[job.jid], "cpu": job.cpu,
                        "wait": max(0.0, turnaround - ran[job.jid]),
                        "turnaround": turnaround,
                    }
                rows.append(row)
                try:
                    self.on_complete(job, row, policy)
                except Exception as exc:     
                    print(f"pysh: could not log job {job.jid}: {exc}")
                job.reported = True
                count += 1
                if count == total:
                    finished.set()

        threads = [threading.Thread(target=dispatcher, daemon=True),
                   threading.Thread(target=logger, daemon=True)]
        threads += [threading.Thread(target=worker, args=(n,), daemon=True)
                    for n in range(1, workers + 1)]
        for thread in threads:
            thread.start()
        try:
            while not finished.is_set():
                self.table.reap()            # main thread does all waiting
                time.sleep(0.005)
        except KeyboardInterrupt:
            print("\nschedule interrupted; unfinished jobs stay queued")
        finally:
            stop.set()
            threads[0].join()
            for thread in threads[2:]:
                thread.join()
            done.put(None)
            threads[1].join()
        return rows, timeline
