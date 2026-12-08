"""What the mapping steps know about a dataset and its organisation: its profile (ADR-0021, ADR-0052) and the locale.

Only metadata: column names, the type every value fits, counts and the format (a date's, an amount's decimal mark).
The profile's minimum, maximum and most frequent values are values from the file, so they are not carried here (plan
D6: no cell value reaches a prompt before masking, P2-T3b).
"""

from __future__ import annotations

from dataclasses import dataclass

from dcs_dsl.formats import AMOUNT_LOCALES, PHONE_REGIONS

# Types the profiler infers (control_api.profiling, ADR-0052): the first check every value passes, else text.
PROFILE_TYPES = frozenset(
    {
        "empty",
        "boolean",
        "integer",
        "decimal",
        "percentage",
        "date",
        "datetime",
        "time",
        "amount",
        "json",
        "text",
    }
)
# An amount column's format: the decimal mark every value was read with.
AMOUNT_FORMATS = frozenset({"decimal_point", "decimal_comma"})


@dataclass(frozen=True)
class Column:
    name: str  # the Bronze column, what col("...") reads
    inferred_type: str  # one of PROFILE_TYPES
    null_count: int = 0  # missing among the rows the profile read
    distinct_count: int = 0  # estimate (HyperLogLog)
    original_name: str | None = None  # the header as the file had it, when Bronze renamed it
    # date, datetime and time columns: the format every value fits (strptime style); amounts: AMOUNT_FORMATS
    format: str | None = None
    ambiguous: bool = False  # a day-first and a month-first date format both fit (day-first was chosen)

    @property
    def names(self) -> tuple[str, ...]:
        return (self.name,) if self.original_name in (None, self.name) else (self.name, self.original_name)


@dataclass(frozen=True)
class Dataset:
    dataset_id: str
    name: str  # the stream (sheet or table name): a hint of what its rows are
    source_id: str
    stream: str
    row_count: int
    scanned_rows: int  # rows the profile read (all of them below the panel's full-scan limit)
    columns: tuple[Column, ...]

    def column(self, name: str) -> Column:
        return next(c for c in self.columns if c.name == name)

    def is_unique(self, column: Column) -> bool:
        """Every row has a value and they all differ, within the 2 % error of the distinct estimate."""
        rows = self.scanned_rows
        return rows > 0 and column.null_count == 0 and column.distinct_count >= rows * 0.98


@dataclass(frozen=True)
class Locale:
    """The organisation's country (ISO 3166 alpha-2) and the currency its books are kept in (ISO 4217): the business
    profile's, which is optional. Without one, an amount column with no currency column next to it gets no rule."""

    country: str
    currency: str | None

    @property
    def amount_locale(self) -> str:
        """``parse_amount``'s locale: the country's own if the DSL has it, else plain 1,234.56 grouping."""
        own = sorted(name for name in AMOUNT_LOCALES if name.endswith(f"_{self.country.upper()}"))
        return own[0] if own else "en_US"

    @property
    def phone_region(self) -> str | None:
        """``phone_e164``'s region for numbers written without a country code, if the DSL knows the country."""
        country = self.country.upper()
        return country if country in PHONE_REGIONS else None
