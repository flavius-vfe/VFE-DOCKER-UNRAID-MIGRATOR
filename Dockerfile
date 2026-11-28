FROM python:3.12-alpine

ARG APP_VERSION=0.0.2
LABEL org.opencontainers.image.source="https://github.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.title="VFE Docker Unraid Migrator" \
      org.opencontainers.image.description="Move one Docker container and its persistent data between two paired Unraid servers" \
      org.opencontainers.image.version="${APP_VERSION}" \
      net.unraid.docker.icon="https://raw.githubusercontent.com/flavius-vfe/VFE-DOCKER-UNRAID-MIGRATOR/dba15b67094be42c1ab84a45a85652e59c196474/web/icons/icon-64.png"

RUN apk upgrade --no-cache \
    && apk add --no-cache rsync docker-cli tar gzip ca-certificates coreutils acl attr tzdata 'krb5-libs>=1.22.3-r0' \
    && mkdir -p /app/web /data /host/mnt /host/var/lib/docker/volumes /host/boot/config/plugins/dockerMan/templates-user

WORKDIR /app
COPY app.py /app/app.py
COPY web /app/web
RUN chmod 0755 /app/app.py && python -m compileall -q /app

ENV VFE_BUILD_VERSION=${APP_VERSION} \
    WEB_PORT=8210 \
    RSYNC_PORT=8211 \
    BIND_ADDRESS=0.0.0.0 \
    DOCKER_HOST=unix:///var/run/docker.sock \
    DATA_DIR=/data \
    HOST_PREFIX=/host \
    ALLOWED_HOST_ROOTS=/mnt,/var/lib/docker/volumes \
    APP_USERNAME=admin \
    SESSION_HOURS=12 \
    STOP_TIMEOUT=30 \
    IMAGE_PULL_TIMEOUT=900 \
    HEALTH_TIMEOUT=120 \
    HEALTH_STABLE_SECONDS=15 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD wget -qO- http://127.0.0.1:${WEB_PORT}/healthz >/dev/null || exit 1

CMD ["python", "/app/app.py"]
