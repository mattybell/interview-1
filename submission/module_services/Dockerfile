# Module service image. One Dockerfile serves every module type; type, version and the config
# schema the service understands are build args, recorded as OCI labels that fleetctl reads.
# Base image pinned by digest (supply chain: a tag can be re-pointed, a digest cannot).
FROM alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc

ARG MODULE_TYPE
ARG VERSION
ARG CONFIG_SCHEMA=1

LABEL org.opencontainers.image.title="module-${MODULE_TYPE}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.vendor="fleetctl demo" \
      com.multiplylabs.module-type="${MODULE_TYPE}" \
      com.multiplylabs.config-schema="${CONFIG_SCHEMA}"

RUN addgroup -S module && adduser -S -G module -H module
COPY --chmod=0555 service.sh /app/service.sh

ENV MODULE_TYPE=${MODULE_TYPE} \
    MODULE_VERSION=${VERSION} \
    CONFIG_SCHEMA=${CONFIG_SCHEMA} \
    CONFIG_DIR=/config

USER module
HEALTHCHECK --interval=10s --timeout=2s CMD test -f /tmp/healthy || exit 1
ENTRYPOINT ["/app/service.sh"]
