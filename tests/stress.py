
"""Repeated scheduler runs: every job finishes once, no zombies, no deadlock."""
import faulthandler
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pyshell.shell import Shell  


def zombies():
    found = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/stat") as f:
                state, ppid = f.read().rsplit(")", 1)[1].split()[:2]
        except OSError:
            continue
        if state == "Z" and int(ppid) == os.getpid():
            found.append(pid)
    return found


def main(rounds=30, jobs=8):
    with tempfile.TemporaryDirectory() as tmp:
        shell = Shell(os.path.join(tmp, "stress.disk"))
        shell.sched.quantum = 0.02
        total = 0
        for i in range(rounds):
            faulthandler.dump_traceback_later(60, exit=True)    
            shell.sched.policy = ("fcfs", "rr", "priority")[i % 3]
            ids = []
            for n in range(jobs):
                cmd = ["sleep", "0.05"] if n % 2 else ["true"]
                out = os.path.join(shell.tmp, f"{i}-{n}")
                open(out, "w").close()
                job = shell.table.launch(cmd, " ".join(cmd), "sched", n % 3, out_path=out)
                shell.sched.queue.push(job)
                ids.append(job.jid)
            rows, _ = shell.sched.run(workers=1 + i % 4)
            assert sorted(r["jid"] for r in rows) == sorted(ids), "lost or duplicated job"
            assert all(r["status"] == 0 for r in rows), "job failed"
            assert not zombies(), f"zombies: {zombies()}"
            assert not shell.table.live() and not len(shell.sched.queue)
            shell.table.forget_done()
            total += len(rows)
        faulthandler.cancel_dump_traceback_later()
        shell.fs.close()
    print(f"PASS: {rounds} rounds, {total} jobs, no lost jobs, zombies or deadlocks")


if __name__ == "__main__":
    main(*map(int, sys.argv[1:]))
