"""Transform worker (Phase 2): loads a dataset into the tenant's core with an accepted Mapping Spec, using
``dcs_transform``. Runs on the Temporal task queue ``transform`` (``dcs_contracts.workflows``). No model gateway in
this process (plan D4)."""
