import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

"""Direct taskbar test - run this and watch the terminal icon in taskbar."""
import time
from ksa.taskbar import TaskbarProgress

tb = TaskbarProgress()
print(f"hwnd: {tb._hwnd}")
print(f"ready: {tb._ready()}")

print("Setting 0% progress...")
tb.set_progress(0, 100)
time.sleep(2)

print("Setting 25%...")
tb.set_progress(25, 100)
time.sleep(2)

print("Setting 50%...")
tb.set_progress(50, 100)
time.sleep(2)

print("Setting 75%...")
tb.set_progress(75, 100)
time.sleep(2)

print("Setting 100%...")
tb.set_progress(100, 100)
time.sleep(2)

print("Indeterminate (pulsing yellow)...")
tb.set_indeterminate()
time.sleep(3)

print("Clearing...")
tb.clear()
print("Done.")
