"""Measure the background-removal memory footprint on this machine.

Runs the server's own BackgroundRemover over sample images and reports resident
memory after loading and after inference, plus the process peak. Compare the
numbers before and after changes that could move them (rembg, onnxruntime or
numpy upgrades, model or session options, new caches) against the deploy
budget in admin/deploy.sh.

Usage: .venv/bin/python admin/memory_profile.py [IMAGE ...]
Defaults to the first five images in .local/images.
"""

from __future__ import annotations

import resource
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.background_removal import (  # noqa: E402
    BackgroundRemover,
    limit_heap_retention,
)


def resident_mib() -> int:
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    raise RuntimeError("VmRSS is unavailable")


def peak_mib() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024


def main() -> int:
    images = [Path(argument) for argument in sys.argv[1:]] or sorted(
        (ROOT / ".local" / "images").glob("*.jpg")
    )[:5]
    if not images:
        print("No sample images; pass image paths explicitly.", file=sys.stderr)
        return 2
    limit_heap_retention()  # as server.cli does before serving
    print(f"start            {resident_mib():5d} MiB")
    remover = BackgroundRemover()
    timings = []
    for path in images:
        data = path.read_bytes()
        started = time.perf_counter()
        remover.remove(data)
        timings.append(time.perf_counter() - started)
        if len(timings) == 1:
            print(f"first removal    {resident_mib():5d} MiB  ({timings[0]:.1f}s incl. model load)")
    print(f"after {len(images)} images   {resident_mib():5d} MiB  (fastest {min(timings):.2f}s)")
    print(f"process peak     {peak_mib():5d} MiB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
