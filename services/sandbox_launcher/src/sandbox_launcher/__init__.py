"""DCS-PIS sandbox launcher (SPEC §7.5, Phase 3 plan D4 and D5, ADR-0086): the only process that holds the container
runtime. It accepts one request shape from the tool runner and runs that tool's image, by digest, in the sandbox."""
