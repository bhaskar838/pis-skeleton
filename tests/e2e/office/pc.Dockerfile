# The office's computer (compose.yml): DCS Bridge as it is installed, and the stand-in for TallyPrime (ADR-0162).
FROM golang:1.27.5-alpine
WORKDIR /src
COPY packages/go/bridge_protocol packages/go/bridge_protocol
COPY bridge_agent bridge_agent
WORKDIR /src/bridge_agent
ENV GOWORK=off CGO_ENABLED=0 GOTOOLCHAIN=local
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    go build -trimpath -ldflags="-s -w" -o /usr/local/bin/ ./cmd/dcs-bridge ./cmd/tally-sim
COPY tests/e2e/office/pc.sh /pc.sh
# The relay's user, whose development CA it reads
USER 10001:10001
CMD ["sh", "/pc.sh"]
