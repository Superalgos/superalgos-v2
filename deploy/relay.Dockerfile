# sarelay alone: the Nostr relay as its own small image (build context = repo root).
#
#   docker buildx build --platform linux/arm64 -f deploy/relay.Dockerfile -t sarelay:test --load .
#
# Contents: the static sarelay binary on a pinned Alpine base (busybox supplies the healthcheck tools), a non-root user,
# and /data for the store. No Python, no Nautilus. The config is mounted at /etc/sarelay/sarelay.toml (see deploy/testrelay).
FROM golang:1.27-alpine@sha256:70bd7ddea8b6cbe5d6943cde279d6b67feb10cc924fb9100d1d8757c1575b280 AS build
WORKDIR /src/relay
COPY relay/ ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/sarelay ./cmd/sarelay

FROM alpine:3.24@sha256:be2656061b536c1883c4034790e21d0a09c5aaaf51968b89368a3c0371ea2c9a
RUN adduser -D -u 10001 sarelay && mkdir -p /data /etc/sarelay && chown sarelay /data
COPY --from=build /out/sarelay /usr/local/bin/sarelay
USER sarelay
VOLUME /data
EXPOSE 7781
ENTRYPOINT ["sarelay"]
CMD ["-config", "/etc/sarelay/sarelay.toml"]
