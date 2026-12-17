
"""The pysh command loop: parsing, builtins and subsystem wiring."""
import os
import shlex
import shutil
import signal
import sys
import tempfile
import time

from .jobs import JobTable
from .memory import PLACEMENTS, Heap, proc_memory
from .scheduler import POLICIES, Scheduler
from .toyfs import FSError, ToyFS

HISTORY, ALIASES, JOBLOG = "/home/history", "/etc/aliases", "/logs/jobs.log"
MAX_LOG = 4096        
KEEP_OUTPUTS = 20    

HELP = """\
job control   CMD &   jobs   fg [%n]   bg [%n]   kill [-SIG] %n|pid
scheduling    submit [-p N] CMD   policy [fcfs|rr|priority]   quantum [sec]
              schedule [workers]                 (lower priority number runs first)
memory        memstat [pid]   heap   alloc [first|best|worst]   output N
file system   fsls [path]   fscat path   fswrite path text   fsmkdir path   fsrm path   fsstat
logs          history   joblog   alias [name=command]   unalias name
              cd [dir]   help   exit"""


class Shell:
    def __init__(self, disk):
        self.fs = ToyFS(disk)
        for d in ("/home", "/etc", "/logs"):
            if not self.fs.exists(d):
                self.fs.mkdir(d)
        self.table = JobTable()
        self.sched = Scheduler(self.table, self._scheduled_job_done)
        self.heap = Heap()
        self.tmp = tempfile.mkdtemp(prefix="pysh-")
        self.interactive = os.isatty(0)
        self.aliases = dict(line.split("=", 1) for line in self._text(ALIASES).splitlines())
        nums = [int(n[4:-4]) for n, _, _ in self.fs.listdir("/logs") if n.startswith("job-")]
        self.next_output = max(nums, default=0) + 1
        self.running = True

    def _text(self, path):
        return self.fs.read(path).decode(errors="replace") if self.fs.exists(path) else ""

    

    def _log(self, job, extra=""):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.fs.append_line(
            JOBLOG, f"{stamp} [{job.jid}] pid={job.pid} status={job.status} "
                    f"cpu={job.cpu:.2f}s {extra}cmd={job.cmd}")

    def _finish(self, job):
        """Log a finished job. Runs in normal code, never in a signal handler,
        so it cannot interrupt a half-done file system write."""
        job.reported = True
        self._log(job)

    def _scheduled_job_done(self, job, row, policy):
        """Logger thread: output -> heap cache -> toy FS, stats -> job log."""
        with open(job.out_path, "rb") as f:
            data = f.read()[-MAX_LOG:]
        os.unlink(job.out_path)
        number, self.next_output = self.next_output, self.next_output + 1
        name = f"/logs/job-{number}.out"
        row["log"] = name
        self.heap.store(name, data)
        self.fs.write(name, data)
        old = sorted((int(n[4:-4]) for n, _, _ in self.fs.listdir("/logs")
                      if n.startswith("job-")), reverse=True)[KEEP_OUTPUTS:]
        for n in old:
            self.fs.remove(f"/logs/job-{n}.out")
            self.heap.free(f"/logs/job-{n}.out")
        self._log(job, f"policy={policy} wait={row['wait']:.2f}s "
                       f"turnaround={row['turnaround']:.2f}s out={name} ")

    # ----- command dispatch -----

    def execute(self, line):
        line = line.strip()
        if not line or line.startswith("#"):
            return
        try:
            self.fs.append_line(HISTORY, line)
            background = line.endswith("&")
            if background:
                line = line[:-1].strip()
            argv = shlex.split(line, comments=True)
            seen = set()
            while argv and argv[0] in self.aliases and argv[0] not in seen:
                seen.add(argv[0])
                argv = shlex.split(self.aliases[argv[0]]) + argv[1:]
            if not argv:
                return
            if argv[-1] == "&":              # "&" that came from an alias
                argv, background = argv[:-1], True
            builtin = getattr(self, "do_" + argv[0], None)
            if builtin:
                builtin(argv[1:])
            else:
                self.run(argv, background)
        except IndexError:
            print("pysh: missing argument (try 'help')")
        except (FSError, ValueError, KeyError, OSError) as exc:
            print(f"pysh: {exc}")

    def run(self, argv, background):
        job = self.table.launch(argv, shlex.join(argv), "shell", background=background)
        if background:
            print(f"[{job.jid}] {job.pid} {job.cmd}")
        else:
            self.foreground(job)

    def foreground(self, job):
        self._give_terminal(job.pid)
        try:
            self.table.resume(job)
            while job.state == "Running":
                try:
                    self.table.reap()
                    time.sleep(0.01)
                except KeyboardInterrupt:     # non-tty Ctrl-C: forward it
                    self.table.signal_job(job, signal.SIGINT)
        finally:
            self._give_terminal(os.getpgrp())
        if job.state == "Stopped":
            print(f"\n[{job.jid}] Stopped  {job.cmd}")
        else:
            if job.status == -signal.SIGINT:
                print()
            self._finish(job)

    def _give_terminal(self, pgid):
        if self.interactive:
            try:
                os.tcsetpgrp(0, pgid)
            except OSError:
                pass

    def _job(self, args):
        live = self.table.live()
        if not args:
            if not live:
                raise ValueError("no current job")
            return live[-1]
        jid = int(args[0].lstrip("%"))
        for job in live:
            if job.jid == jid:
                return job
        raise ValueError(f"no such job: %{jid}")

    def notify(self):
        self.table.reap()
        for job in list(self.table.jobs.values()):
            if job.state == "Done" and not job.reported:
                if job.kind == "sched":       # killed while still queued
                    self.sched.queue.remove(job)
                    if os.path.exists(job.out_path):
                        os.unlink(job.out_path)
                print(f"[{job.jid}] Done({job.status})  {job.cmd}")
                self._finish(job)
        self.table.forget_done()

    # ----- builtins: shell -----

    def do_jobs(self, args):
        self.notify()
        for job in self.table.live():
            prio = f"  (priority {job.priority})" if job.kind == "sched" else ""
            print(f"[{job.jid}] {job.pid:<7} {job.state:<8} {job.cmd}{prio}")

    def do_fg(self, args):
        job = self._job(args)
        if job.kind == "sched":
            raise ValueError("job belongs to the scheduler; use 'schedule'")
        print(job.cmd)
        self.foreground(job)

    def do_bg(self, args):
        job = self._job(args)
        if job.kind == "sched":
            raise ValueError("job belongs to the scheduler; use 'schedule'")
        self.table.resume(job)
        print(f"[{job.jid}] {job.cmd} &")

    def do_kill(self, args):
        sig = signal.SIGTERM
        if args and args[0].startswith("-"):
            name = args.pop(0)[1:].upper()
            sig = signal.Signals(int(name)) if name.isdigit() else signal.Signals[
                "SIG" + name.removeprefix("SIG")]
        if not args:
            raise ValueError("usage: kill [-SIG] %job|pid")
        if not args[0].startswith("%"):
            os.kill(int(args[0]), sig)
            return
        job = self._job(args)
        if job.kind == "sched" and sig in (signal.SIGCONT, signal.SIGSTOP, signal.SIGTSTP):
            raise ValueError("the scheduler controls when this job runs")
        self.table.signal_job(job, sig)
        if sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            self.table.signal_job(job, signal.SIGCONT)   # let a stopped job die
        time.sleep(0.05)
        self.notify()

    def do_cd(self, args):
        os.chdir(os.path.expanduser(args[0] if args else "~"))

    def do_help(self, args):
        print(HELP)

    def do_exit(self, args):
        self.running = False

    # ----- builtins: scheduling -----

    def do_submit(self, args):
        priority = 5
        if args[:1] == ["-p"]:
            priority, args = int(args[1]), args[2:]
        if not args:
            raise ValueError("usage: submit [-p N] command")
        if not shutil.which(args[0]):
            raise ValueError(f"{args[0]}: command not found")
        fd, out = tempfile.mkstemp(dir=self.tmp)
        os.close(fd)
        job = self.table.launch(args, shlex.join(args), "sched", priority, out_path=out)
        self.sched.queue.push(job)
        print(f"[{job.jid}] {job.pid} queued (priority {priority})  {job.cmd}")

    def do_policy(self, args):
        if args:
            if args[0] not in POLICIES:
                raise ValueError(f"policy must be one of {', '.join(POLICIES)}")
            self.sched.policy = args[0]
        print(f"policy: {self.sched.policy}")

    def do_quantum(self, args):
        if args:
            value = float(args[0])
            if not 0.02 <= value <= 60:
                raise ValueError("quantum must be between 0.02 and 60 seconds")
            self.sched.quantum = value
        print(f"quantum: {self.sched.quantum}s")

    def do_schedule(self, args):
        workers = int(args[0]) if args else 1
        if not 1 <= workers <= 16:
            raise ValueError("workers must be 1-16")
        self.notify()
        if not len(self.sched.queue):
            print("nothing queued; use submit")
            return
        quantum = f" quantum={self.sched.quantum}s" if self.sched.policy == "rr" else ""
        print(f"policy={self.sched.policy}{quantum} workers={workers}")
        rows, timeline = self.sched.run(workers)
        if not rows:
            return
        print("slices:", " ".join(f"w{w}:{j}[{a:.2f}-{b:.2f}]" for w, j, a, b in timeline))
        print(f"{'job':<4} {'pri':>3} {'exit':>4} {'resp':>6} {'wait':>6} {'run':>6} "
              f"{'cpu':>6} {'turn':>6}  command")
        for r in rows:
            print(f"{r['jid']:<4} {r['priority']:>3} {r['status']:>4} {r['response']:>6.2f} "
                  f"{r['wait']:>6.2f} {r['run']:>6.2f} {r['cpu']:>6.2f} "
                  f"{r['turnaround']:>6.2f}  {r['cmd']} -> {r.get('log', '?')}")
        print(f"average wait {sum(r['wait'] for r in rows) / len(rows):.2f}s  "
              f"average turnaround {sum(r['turnaround'] for r in rows) / len(rows):.2f}s")
        self.table.forget_done()

    # ----- builtins: memory -----

    def do_memstat(self, args):
        self.table.reap()
        if args:
            targets = [("-", int(args[0]), "")]
        else:
            targets = [("sh", os.getpid(), "pysh")]
            targets += [(j.jid, j.pid, j.cmd if j.started else
                         f"{j.cmd}  (forked, not yet exec'd)") for j in self.table.live()]
        print(f"{'job':<4} {'pid':<7} {'RSS':>10} {'VSZ':>10}  command")
        for jid, pid, cmd in targets:
            mem = proc_memory(pid)
            if mem is None:
                print(f"{jid!s:<4} {pid:<7} (gone)")
            else:
                print(f"{jid!s:<4} {pid:<7} {mem[0] / 1024:>7.1f} MB "
                      f"{mem[1] / 1024:>7.1f} MB  {cmd}")

    def do_heap(self, args):
        print(self.heap.report())

    def do_alloc(self, args):
        if args:
            if args[0] not in PLACEMENTS:
                raise ValueError(f"placement must be one of {', '.join(PLACEMENTS)}")
            self.heap.placement = args[0]
        print(f"placement: {self.heap.placement}-fit")

    def do_output(self, args):
        """Show a job's output, from the heap cache if present, else the disk."""
        name = f"/logs/job-{int(args[0])}.out"
        data, source = self.heap.load(name), "heap cache"
        if data is None:
            data, source = self.fs.read(name), "toy FS"
            self.heap.store(name, data)
        print(f"-- {name} from {source} --")
        print(data.decode(errors="replace"), end="")

    # ----- builtins: file system and logs -----

    def do_fsls(self, args):
        for name, kind, size in self.fs.listdir(args[0] if args else "/"):
            print(f"{size:>6}  {name}{'/' if kind == 'dir' else ''}")

    def do_fscat(self, args):
        print(self.fs.read(args[0]).decode(errors="replace"), end="")

    def do_fswrite(self, args):
        self.fs.write(args[0], (" ".join(args[1:]) + "\n").encode())

    def do_fsmkdir(self, args):
        self.fs.mkdir(args[0])

    def do_fsrm(self, args):
        self.fs.remove(args[0])

    def do_fsstat(self, args):
        s = self.fs.stat()
        print(f"files {s['files']}  dirs {s['dirs']}  used {s['used']}/{s['total']}  "
              f"free {s['free']}")

    def do_history(self, args):
        for i, line in enumerate(self._text(HISTORY).splitlines(), 1):
            print(f"{i:>4}  {line}")

    def do_joblog(self, args):
        print(self._text(JOBLOG), end="")

    def _save_aliases(self):
        self.fs.write(ALIASES, "".join(f"{k}={v}\n" for k, v in self.aliases.items()).encode())

    def do_alias(self, args):
        if not args:
            for name, value in self.aliases.items():
                print(f"{name}={value}")
            return
        name, sep, value = " ".join(args).partition("=")
        if not sep or not name or " " in name or not value or "\n" in value:
            raise ValueError('usage: alias name="command"')
        if name in ("alias", "unalias", "exit"):
            raise ValueError(f"cannot alias {name}")
        self.aliases[name] = value
        self._save_aliases()

    def do_unalias(self, args):
        del self.aliases[args[0]]
        self._save_aliases()

    # ----- main loop -----

    def loop(self, source=None):
        signal.signal(signal.SIGCHLD, lambda *_: self.table.reap())
        for sig in (signal.SIGQUIT, signal.SIGTSTP, signal.SIGTTOU, signal.SIGTTIN):
            signal.signal(sig, signal.SIG_IGN)

        def terminate(*_):
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGHUP, terminate)
        try:
            while self.running:
                try:
                    self.notify()
                    if source:
                        line = source.readline()
                        if not line:
                            break
                        print(f"pysh> {line.rstrip()}")
                    else:
                        line = input("pysh> ")
                    sys.stdout.flush()
                    self.execute(line)
                except KeyboardInterrupt:
                    print()
                except EOFError:
                    break
        finally:
            self.table.shutdown()
            self.notify()
            shutil.rmtree(self.tmp, ignore_errors=True)
            self.fs.close()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="PyShell OS")
    parser.add_argument("script", nargs="?", help="file of commands to run")
    parser.add_argument("--disk", default="pysh.disk", help="disk image path")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        sys.exit("pysh needs Linux (or WSL): it uses fork and /proc")
    sys.stdout.reconfigure(line_buffering=True)
    try:
        import readline  # noqa: F401  (line editing at the prompt)
    except ImportError:
        pass
    try:
        shell = Shell(args.disk)
    except FSError as exc:
        sys.exit(f"pysh: {exc}")
    source = open(args.script) if args.script else (None if os.isatty(0) else sys.stdin)
    shell.loop(source)
