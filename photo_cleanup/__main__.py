import sys

print("photo_cleanup starting...", flush=True)
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except (AttributeError, OSError):
    pass

from photo_cleanup.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
