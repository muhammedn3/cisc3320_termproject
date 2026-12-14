
"""CPU-bound job: burns N seconds of CPU time (time spent stopped does not count)."""
import sys
import time

seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0
x = 0
while time.process_time() < seconds:
    x = (x * 31 + 7) % 1_000_003
print(f"work.py finished {seconds}s of CPU, result={x}")
