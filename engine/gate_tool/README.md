# The gate tool

`acme.membership_plans`, the example in [../README.md](../README.md), built from that guide alone (P3-T10). It is
the Phase 3 gate's proof that the guide is enough and that a new tool needs no change to the exoskeleton:
`services/tool_runner/tests/test_runs_docker.py` builds this folder as the guide says and signs the image. It then
takes the image through every step:

- import by digest;
- the contract test in the sandbox;
- publishing;
- a gym's assessment (Primary);
- activation, and a run started through the API.

No code of the exoskeleton names it.

Its three files are the guide's code blocks, byte for byte, and `engine/reference_tools/tests/test_guide.py` keeps
them so. Change the guide first, then copy its blocks here.
