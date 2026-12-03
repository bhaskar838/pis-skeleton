"""Parse sandbox (P1-T3b, plan D2, ADR-0013): runs format parsers on received files in a container with no network,
no credentials, a read-only root file system and no capabilities, as uid 10001. parse-worker sends each file over a
Unix socket (``parse_worker.sandbox_protocol``); every job runs in a child process with resource limits."""
