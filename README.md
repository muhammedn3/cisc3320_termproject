# PyShell OS

A CISC 3320 term project that brings several operating system concepts together into one Python shell. It includes job control, CPU scheduling, concurrency, memory management, and a toy file system. Writtten with AI Assistance (Claude)

## Requirements

- Linux or Windows with WSL. The project uses `fork`, process groups, and `/proc`, so macOS is not supported.
- Python 3.9 or newer.
- No additional packages are needed.

## Running the Project

Start the interactive shell:

```sh
python3 pysh.py
```

You can also run a script or choose a different disk image:

```sh
python3 pysh.py demo.txt
python3 pysh.py --disk my.disk
```

The default disk image is `./pysh.disk`.

## Reproducing the Results

To run the demos and tests from a fresh disk image:

```sh
rm -f pysh.disk
python3 pysh.py demo.txt
python3 pysh.py demo_restart.txt
python3 -m unittest tests.test_units
python3 tests/stress.py
```

Here's what each command does:

- `demo.txt` runs examples using all five subsystems.
- `demo_restart.txt` starts a new process and checks whether history, aliases, and logs were saved.
- `tests.test_units` runs the unit tests.
- `tests/stress.py` runs the scheduler multiple times using all scheduling policies.

PIDs, timings, memory sizes, and `work.py` results may be different each time the program runs.

Some features, such as Ctrl-Z, Ctrl-C, `fg`, and `bg`, need to be tested in the interactive shell. For example:

```text
pysh> sleep 30          (press Ctrl-Z)
pysh> jobs
pysh> bg
pysh> fg %1             (press Ctrl-C)
```

## Available Commands

| Area | Commands |
|---|---|
| Job control | `cmd &`, `jobs`, `fg [%n]`, `bg [%n]`, `kill [-SIG] %n\|pid` |
| Scheduling | `submit [-p N] cmd`, `policy fcfs\|rr\|priority`, `quantum sec`, `schedule [workers]` |
| Memory | `memstat [pid]`, `heap`, `alloc first\|best\|worst`, `output N` |
| File system | `fsls`, `fscat`, `fswrite`, `fsmkdir`, `fsrm`, `fsstat` |
| Other | `history`, `joblog`, `alias name="cmd"`, `unalias`, `cd`, `help`, `exit` |

Pipes and input/output redirection are not supported.

## How Everything Works Together

The different parts of the project work together rather than running completely separately.

1. `submit` creates a real process using `fork`. The process pauses before running its command and gets added to the job queue.
2. `schedule` starts queued processes using `SIGCONT`. With round-robin scheduling, it can pause running processes using `SIGSTOP` when their time slice expires.
3. When a job finishes, its captured output is stored in the toy heap (which acts like a cache) and then saved to the toy file system.
4. Job statistics are saved to `/logs/jobs.log`.
5. The `output N` command checks the heap first. If the output isn't there, it reads it from the disk.

## Concurrency Design

The project uses multiple threads and shared buffers to handle jobs and their results.

The general flow looks like this:

```text
JobQueue -> dispatcher -> ready buffer -> workers -> done buffer -> logger -> heap, toy FS
    ^                                                        |
    +---------------- RR quantum expired -------------------+
```

Shared data is protected using locks and condition variables:

| Shared state | Protected by |
|---|---|
| Job queue | Condition variable (`JobQueue.cond`) |
| Ready and done buffers | Bounded buffer with one lock and `not_empty` / `not_full` conditions |
| Job table (states and signalling) | `JobTable.lock` (reentrant) |
| Timing statistics and timeline | `stats_lock` |
| Toy heap | `Heap.lock` |
| Toy FS inodes and disk image | `ToyFS.lock`; `flock` prevents another shell from using the same disk at the same time |

A few additional decisions help avoid concurrency problems:

- Only the main thread calls `wait`, so child processes are collected in one place.
- Processes are only forked when there are no worker threads running.
- The program checks a process's state under the job table lock before sending it a signal. This prevents signals from being sent to processes that have already exited and been collected.
- Disk writes are handled outside the `SIGCHLD` handler.

## Definitions

All times are measured in seconds from the start of `schedule`.

- **Response:** Time until a job is first dispatched.
- **Turnaround:** Total time until a job finishes.
- **Run:** Total time a job spends dispatched, including time spent sleeping.
- **Wait:** Turnaround time minus run time.
- **CPU:** User time plus system time, measured using `wait4`.

For priority scheduling, jobs with lower priority numbers run first. This policy is non-preemptive.

When multiple workers are used, multiple jobs can run at the same time and share the available CPUs.

## Limitations

There are a few things to keep in mind when using the project:

- The Linux kernel still handles actual CPU scheduling. This project controls which jobs are allowed to run.
- Jobs waiting in the queue have not called `exec` yet, so `memstat` displays the memory usage of the forked shell process instead.
- The toy heap manages its own byte array and does not directly manage process memory.
- The toy file system uses 256 blocks of 1 KB each. Every change rewrites the disk image. This makes saving more reliable, but can become slow with larger amounts of data.
- Logs have size limits: 4 KB per job, 20 output files, and 100 history and job log lines.
- The job queue and job table are not saved when the shell exits, so they are not restored after restarting.


