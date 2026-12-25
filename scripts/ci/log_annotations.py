"""Turn the end of a job's log into GitHub Actions error annotations: `log_annotations.py <title> <log>`.

Annotations are readable without signing in, unlike raw job logs, so a failed job is diagnosable from the API. Lines
that say a Go package passed, or has no tests, are left out.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

MOST = 20_000  # characters of the log: five notes, of the ten a step may leave
EACH = 4_000


def main(title: str, path: str) -> int:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr] # Windows' own code page otherwise
    log = Path(path).read_text(encoding="utf-8", errors="replace")
    said = "\n".join(line for line in log.splitlines() if not re.match(r"ok\s|\?\s", line))[-MOST:]
    for at in range(0, len(said), EACH):
        words = said[at : at + EACH].replace("%", "%25").replace("\r", "").replace("\n", "%0A")
        print(f"::error title={title}::{words}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
