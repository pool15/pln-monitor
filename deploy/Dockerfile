# pln-monitor container image. Build from the repository root:
#
#   docker build -f deploy/Dockerfile -t pln-monitor .
#
# Two stages: the first builds plcstat, plctone and int6ktone from the pinned
# open-plc-utils commit with the AV2 patch (plctone-patch/build.sh, which runs
# the patch's replay test first); the second is the runtime: Debian's Python,
# numpy and matplotlib, those three tools and the app. Nothing from the build
# stage but the three binaries and open-plc-utils' licence reaches the runtime.
#
# The tools open raw layer-2 sockets, so they carry the CAP_NET_RAW file
# capability and the app runs as an unprivileged user (uid 10001). The
# container still needs host networking and CAP_NET_RAW: see
# deploy/docker-compose.yml and deploy/README.md.

ARG DEBIAN=debian:trixie-slim

# ---- build: the patched open-plc-utils tools ---------------------------------
FROM ${DEBIAN} AS tools
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git gcc make libc6-dev python3 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY plctone-patch/ plctone-patch/
RUN bash plctone-patch/build.sh --src /build/open-plc-utils --install /out/bin \
 && install -D -m 0644 /build/open-plc-utils/LICENSE /out/doc/LICENSE \
 && install -D -m 0644 /build/open-plc-utils/NOTICES /out/doc/NOTICES

# ---- runtime ---------------------------------------------------------------------
FROM ${DEBIAN}
# Set by the release workflow: the release version (from its git tag) and commit.
ARG PLN_VERSION=
ARG PLN_COMMIT=
LABEL org.opencontainers.image.title="pln-monitor" \
      org.opencontainers.image.description="Read-only monitor for QCA7500 (HomePlug AV2) powerline networks" \
      org.opencontainers.image.licenses="ISC" \
      org.opencontainers.image.source="https://github.com/pool15/pln-monitor" \
      org.opencontainers.image.version="${PLN_VERSION}" \
      org.opencontainers.image.revision="${PLN_COMMIT}"

# `upgrade` picks up Debian security fixes newer than the base image, so a rebuild
# of an unchanged release still gets them (docs/releasing.md, "Base-image refreshes").
RUN apt-get update \
 && apt-get upgrade -y \
 && apt-get install -y --no-install-recommends python3 python3-numpy python3-matplotlib tzdata libcap2-bin \
 && rm -rf /var/lib/apt/lists/*

COPY --from=tools /out/bin/ /usr/local/bin/
COPY --from=tools /out/doc/ /usr/share/doc/open-plc-utils/
# Privilege model (docs/design.md, "Container privileges"): the app runs as an
# unprivileged user and CAP_NET_RAW sits on the three tools as a file capability,
# not on Python, so the app itself can't open a raw socket. File capabilities
# don't work under no-new-privileges, so the compose file can't set it; instead
# every setuid/setgid bit in the image is removed, which takes away what
# no-new-privileges would guard against. setcap itself is removed after use.
RUN find / -xdev -type f -perm /6000 -exec chmod ug-s {} + \
 && setcap cap_net_raw+ep /usr/local/bin/plcstat \
 && setcap cap_net_raw+ep /usr/local/bin/plctone \
 && setcap cap_net_raw+ep /usr/local/bin/int6ktone \
 && apt-get purge -y libcap2-bin && apt-get autoremove -y \
 && useradd --uid 10001 --user-group --home-dir /data --no-create-home --shell /usr/sbin/nologin pln \
 && install -d -o pln -g pln -m 0700 /data

WORKDIR /opt/pln-monitor
COPY LICENSE README.md ./
COPY collector/ collector/
COPY web/ web/
COPY analysis/ analysis/
COPY regulatory/ regulatory/
COPY samples/ samples/

ENV PLC_DATA_DIR=/data \
    PLN_VERSION=${PLN_VERSION} \
    PLN_COMMIT=${PLN_COMMIT} \
    MPLCONFIGDIR=/tmp/matplotlib \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER pln
VOLUME ["/data"]
EXPOSE 8080 9712
# Healthy when the web UI answers on its port (on the bind address if one is set).
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
  CMD ["python3", "-c", "import os, urllib.request; h = os.environ.get('PLC_BIND') or '127.0.0.1'; h = '[%s]' % h if ':' in h else h; urllib.request.urlopen('http://%s:%s/api/auth' % (h, os.environ.get('PLC_WEB_PORT', '8080')), timeout=8)"]
ENTRYPOINT ["python3", "/opt/pln-monitor/collector/collector.py"]
