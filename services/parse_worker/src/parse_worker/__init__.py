"""Ingest worker (Phase 1): moves received files into the tenant's landing zone and, from P1-T2a, through the
parse pipeline into Bronze. Runs on the Temporal task queue ``ingest`` (``dcs_contracts.workflows``)."""
