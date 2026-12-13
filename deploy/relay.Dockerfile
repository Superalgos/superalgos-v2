# sarelay alone: the Nostr relay as its own small image (build context = repo root).
#
#   docker buildx build --platform linux/arm64 -f deploy/relay.Dockerfile -t sarelay:test --load .
#
# Contents: the static sarelay binary on a pinned Alpine base (busybox supplies the healthcheck tools), a non-root user,
# and /data for the store. No Python, no Nautilus. The config is mounted at /etc/sarelay/sarelay.toml (see deploy/testrelay).
FROM golang:1.27-alpine@sha256:f92b6ef800e499660581efdabdf25d9d817a9d124eaf900924f0504e7e27e12d AS build
WORKDIR /src/relay
COPY relay/ ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/sarelay ./cmd/sarelay

FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc
RUN adduser -D -u 10001 sarelay && mkdir -p /data /etc/sarelay && chown sarelay /data
COPY --from=build /out/sarelay /usr/local/bin/sarelay
USER sarelay
VOLUME /data
EXPOSE 7781
ENTRYPOINT ["sarelay"]
CMD ["-config", "/etc/sarelay/sarelay.toml"]
