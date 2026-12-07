"""The SPSS and Stata files of the Messy Data Corpus (P1-T13b, SPEC §14.5), written with ReadStat (pyreadstat).

pyreadstat writes from a pandas DataFrame and the workspace has no pandas, so this runs with it added for the run:
``uv run --with pandas python scripts/corpus/messy/statistical.py`` (``build.sh`` does). The files' creation stamps
are set to 2026-01-01 00:00, so a rebuild with the same pyreadstat gives the same bytes. Every value is made up.
"""

from __future__ import annotations

import random
import re
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pyreadstat

ROOT = Path(__file__).resolve().parents[3]
OUT = ROOT / "fixtures" / "corpus" / "d_brightpath_agency"
CLIENTS = ["Northgate Housing", "Fenwick & Lowe", "Harbour Credit Union", "Oakmere Trust", "Penrose Retail",
           "Calder Analytics", "St Brides Charity", "Kestrel Foods"]  # fmt: skip


def fixed_sav_stamp(data: bytes) -> bytes:
    """The SAV header's creation date (9 bytes) and time (8) sit at offset 92."""
    return data[:92] + b"01 Jan 26" + b"00:00:00" + data[109:]


def fixed_dta_stamp(data: bytes) -> bytes:
    stamp = b"<timestamp>\x1101 Jan 2026 00:00</timestamp>"
    fixed, count = re.subn(rb"<timestamp>\x11.{17}</timestamp>", stamp, data, count=1, flags=re.DOTALL)
    if count != 1:
        raise ValueError("no 17-character timestamp in the Stata header")
    return fixed


def survey(path: Path) -> None:
    rng = random.Random(4242)  # noqa: S311 - made-up fixture values
    sectors = {1: "Retail", 2: "Financial services", 3: "Public sector", 4: "Charity"}
    rows = []
    for n in range(1, 41):
        rows.append(
            {
                "respondent": n,
                "client": rng.choice(CLIENTS),
                "sector": float(rng.choice(list(sectors))),
                "nps": float(rng.randrange(0, 11)) if rng.random() > 0.1 else None,
                "satisfaction": float(rng.randrange(1, 6)),
                "would_recommend": float(rng.choice([1, 1, 2, 9])),
                "comment": rng.choice(
                    ["", "Great team", "Slow to reply in August", "Too expensive", "Clear reports"]
                ),
            }
        )
    pyreadstat.write_sav(
        pd.DataFrame(rows),
        str(path),
        file_label="Brightpath client survey 2025",
        column_labels={
            "respondent": "Respondent number",
            "client": "Client organisation",
            "sector": "Sector",
            "nps": "How likely are you to recommend us (0-10)?",
            "satisfaction": "Overall satisfaction",
            "would_recommend": "Would you work with us again?",
            "comment": "Anything else?",
        },
        variable_value_labels={
            "sector": sectors,
            "satisfaction": {1: "Very poor", 2: "Poor", 3: "Fair", 4: "Good", 5: "Excellent"},
            "would_recommend": {1: "Yes", 2: "No", 9: "Don't know"},
        },
        missing_ranges={"would_recommend": [9]},
    )


def panel(path: Path) -> None:
    rng = random.Random(4343)  # noqa: S311 - made-up fixture values
    regions = {1: "London", 2: "South East", 3: "North West", 4: "Scotland", 5: "Wales"}
    rows = []
    for panel_id in range(1001, 1016):
        for wave in (1, 2, 3):
            rows.append(
                {
                    "panel_id": panel_id,
                    "wave": wave,
                    "region": rng.choice(list(regions)),
                    "spend_gbp": round(rng.uniform(20, 900), 2),
                    "interviewed": date(2025, 3 * wave, 1)
                    + timedelta(days=rng.randrange(28)),  # dates: %td days
                }
            )
    pyreadstat.write_dta(
        pd.DataFrame(rows),
        str(path),
        file_label="Panel spend survey, three waves",
        column_labels={"spend_gbp": "Monthly spend on agencies (GBP)", "interviewed": "Interview date"},
        variable_value_labels={"region": regions},
        variable_format={"interviewed": "%td"},
    )


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        for name, write, fix in (
            ("client_survey_2025.sav", survey, fixed_sav_stamp),
            ("market_research_panel.dta", panel, fixed_dta_stamp),
        ):
            work = Path(tmp) / name
            write(work)
            (OUT / name).write_bytes(fix(work.read_bytes()))
            print(f"wrote {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
