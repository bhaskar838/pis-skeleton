"""Turn `trivy fs --format json` output (stdin) into GitHub Actions error annotations.

Annotations are readable without signing in, unlike raw job logs, so a failed scan is diagnosable from the API.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    report = json.load(sys.stdin)
    count = 0
    for result in report.get("Results") or []:
        for v in result.get("Vulnerabilities") or []:
            count += 1
            print(
                f"::error title=trivy {v.get('Severity')} {v.get('VulnerabilityID')}::"
                f"{v.get('PkgName')} {v.get('InstalledVersion')} -> fixed in {v.get('FixedVersion') or 'n/a'} "
                f"({result.get('Target')})"
            )
    print(f"{count} finding(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
