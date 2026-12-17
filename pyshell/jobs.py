
"""Process creation, job table and reaping (fork / exec / wait, signals)."""
import os
import signal
import threading
import time

CHILD_DEFAULTS = (signal.SIGINT, signal.SIGQUIT, signal.SIGTSTP, signal.SIGTTIN,
                  signal.SIGTTOU, signal.SIGCHLD, signal.SIGPIPE, signal.SIGTERM,
                  signal.SIGHUP)


class Job:
    def __init__(self, jid, cmd, kind, priority=5):
        self.jid = jid
        self.cmd = cmd
        self.kind = kind             
        self.priority = priority
        self.pid = None
        self.state = "Running"        
        self.status = None            
        self.cpu = 0.0
        self.submitted = time.monotonic()
        self.finished = None
        self.done = threading.Event()
        self.out_path = None         
        self.reported = False
        self.started = kind == "shell"  

class JobTable:
    """Shared by the shell, the reaper and scheduler workers; guarded by self.lock."""

    def __init__(self):
        self.lock = threading.RLock()
        self.jobs = {}                

    def _next_id(self):
        return max(self.jobs, default=0) + 1

    def launch(self, argv, cmd, kind, priority=5, background=False, out_path=None):
        """fork + exec in a new process group. 'sched' jobs start out stopped."""
        # Block SIGCHLD so the child cannot be reaped before it is in the table.
        old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD})
        try:
            pid = os.fork()
            if pid == 0:
                self._child(argv, kind, background, out_path, old)
            try:
                os.setpgid(pid, pid)      # also done in the child (avoids a race)
            except OSError:
                pass
            with self.lock:
                job = Job(self._next_id(), cmd, kind, priority)
                job.pid = pid
                job.out_path = out_path
                if kind == "sched":
                    # Wait until the child has really stopped, so a later
                    # SIGCONT cannot arrive before its SIGSTOP.
                    os.waitpid(pid, os.WUNTRACED)
                    job.state = "Queued"
                self.jobs[job.jid] = job
            return job
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)

    def _child(self, argv, kind, background, out_path, mask):
        try:
            os.setpgid(0, 0)
            for sig in CHILD_DEFAULTS:
                signal.signal(sig, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if out_path:
                fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.dup2(fd, 1)
                os.dup2(fd, 2)
            if kind == "sched" or (background and not os.isatty(0)):
                os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
            if kind == "sched":
                os.kill(os.getpid(), signal.SIGSTOP)
            os.execvp(argv[0], argv)
        except FileNotFoundError:
            os.write(2, f"pysh: {argv[0]}: command not found\n".encode())
        except BaseException as exc:
            os.write(2, f"pysh: {argv[0]}: {exc}\n".encode())
        finally:
            os._exit(127)

    def reap(self):
        """Collect every child state change without blocking (no zombies).
        Only ever called on the main thread."""
        with self.lock:
            while True:
                try:
                    pid, status, usage = os.wait4(
                        -1, os.WNOHANG | os.WUNTRACED | os.WCONTINUED)
                except ChildProcessError:
                    break
                if pid == 0:
                    break
                job = next((j for j in list(self.jobs.values())
                            if j.pid == pid and j.state != "Done"), None)
                if job is None:
                    continue
                if os.WIFSTOPPED(status):
                    
                    if job.kind == "shell":
                        job.state = "Stopped"
                elif os.WIFCONTINUED(status):
                    if job.kind == "shell":
                        job.state = "Running"
                else:
                    job.state = "Done"
                    job.status = os.waitstatus_to_exitcode(status)
                    job.cpu = usage.ru_utime + usage.ru_stime
                    job.finished = time.monotonic()
                    job.done.set()

    def signal_job(self, job, sig):
        """Signal the whole process group, never a reaped (reusable) pid."""
        with self.lock:
            if job.state == "Done":
                return False
            try:
                os.killpg(job.pid, sig)
                return True
            except ProcessLookupError:
                return False

    def resume(self, job):
        """Mark a shell job running and SIGCONT it, unless it already exited."""
        with self.lock:
            if job.state != "Done":
                job.state = "Running"
                self.signal_job(job, signal.SIGCONT)

    def live(self):
        with self.lock:
            return [j for j in self.jobs.values() if j.state != "Done"]

    def forget_done(self):
        with self.lock:
            for jid in [j.jid for j in self.jobs.values()
                        if j.state == "Done" and j.reported]:
                del self.jobs[jid]

    def shutdown(self):
        """Kill and reap everything so the shell leaves no orphans or zombies."""
        for job in self.live():
            self.signal_job(job, signal.SIGKILL)
        deadline = time.monotonic() + 3
        while self.live() and time.monotonic() < deadline:
            self.reap()
            time.sleep(0.01)
