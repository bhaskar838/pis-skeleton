"""The LeadSquared connector (P4-T7d, ADR-0131)."""

from __future__ import annotations

from dcs_connector_leadsquared.connector import HOSTS, LEAD_FIELDS, LeadSquared, lead_record, lsq_time

__all__ = ["HOSTS", "LEAD_FIELDS", "LeadSquared", "lead_record", "lsq_time"]
