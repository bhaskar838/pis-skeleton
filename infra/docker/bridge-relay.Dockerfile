# The Bridge Relay (ADR-0159): one static Go binary on an empty image. There is no shell or other program in it, and it
# writes nowhere but the development CA's folder. Its toolchain is the one go.work names.
FROM golang:1.27.5-alpine AS build
WORKDIR /src
COPY packages/go/bridge_protocol packages/go/bridge_protocol
COPY services/bridge_relay services/bridge_relay
WORKDIR /src/services/bridge_relay
ENV GOWORK=off CGO_ENABLED=0 GOTOOLCHAIN=local
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    go build -trimpath -ldflags="-s -w" -o /out/bridge-relay ./cmd/bridge-relay && mkdir /empty

FROM scratch
# AWS KMS and the Control DB are verified against the public CAs
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build --chown=10001:10001 /empty /var/lib/dcs/bridge
COPY --from=build /out/bridge-relay /bridge-relay
USER 10001:10001
EXPOSE 8443
ENTRYPOINT ["/bridge-relay"]
