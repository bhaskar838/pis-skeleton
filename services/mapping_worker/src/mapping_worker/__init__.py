"""The mapping worker (SPEC §6.4; Phase 2 plan D3, D8): a profiled dataset becomes a Mapping Spec draft.

The steps are plain functions, so each is tested without Temporal or a database:

1. ``classify``: which CBM entity a row of the dataset is, and which others it also creates (names and synonyms
   from the field dictionary, the profiled column types).
2. ``rules``: a draft from the same matches, written in the Transform DSL. It needs no model, so it is also the
   whole proposal when the organisation's ``llm_processing`` mode is ``off``.
3. ``prompting``: the ``map_fields`` prompt's inputs (metadata only, never cell values) and the model's answer
   turned back into a proposal; ``reconcile`` lowers the confidence of whatever only the model saw.
4. ``spec``: the proposal as a Mapping Spec v1 document, its dry run (it must compile for this dataset) and the
   decision: auto-accepted at or above τ_auto, otherwise a draft for a person.

Model output is a spec, never code (§0 rule 4): it reaches the transform only through the contract and the
compiler.
"""
