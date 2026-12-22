"""The Google Analytics 4 connector (P4-T7k, ADR-0141)."""

from __future__ import annotations

from dcs_connector_google_analytics_4.connector import (
    GoogleAnalytics4,
    ReportPages,
    named_row,
    property_id,
    report_body,
)

__all__ = ["GoogleAnalytics4", "ReportPages", "named_row", "property_id", "report_body"]
