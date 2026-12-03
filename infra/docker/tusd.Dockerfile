# tusd (resumable uploads, ADR-0014) with our file hooks baked in. Bump the tag deliberately: the hook protocol
# (JSON on stdin/stdout) and flags are tusd v2.
FROM tusproject/tusd:v2.10.4

COPY --chmod=0555 infra/tusd/hook.sh /srv/tusd-hooks/pre-create
COPY --chmod=0555 infra/tusd/hook.sh /srv/tusd-hooks/post-finish
COPY --chmod=0555 infra/tusd/hook.sh /srv/tusd-hooks/post-terminate

# Inherited from the base image: non-root user "tusd" (uid 1000), entrypoint tusd.
