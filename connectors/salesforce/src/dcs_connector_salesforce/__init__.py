"""The Salesforce connector (P4-T7c, ADR-0130)."""

from __future__ import annotations

from dcs_connector_salesforce.connector import API, BULK, OBJECTS, NextRecords, Salesforce, soql

__all__ = ["API", "BULK", "OBJECTS", "NextRecords", "Salesforce", "soql"]
