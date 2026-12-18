# Official kleinanzeigen-bot image (Debian trixie, Chromium, KasmVNC, bot at /opt/kleinanzeigen-bot).
# Multi-arch index (amd64 + arm64), pinned by digest: a silent bot update on rebuild could change
# its behaviour. This is `latest` as of 2026-12-18. To update, replace the digest deliberately:
#   docker buildx imagetools inspect ghcr.io/second-hand-friends/kleinanzeigen-bot:latest
FROM ghcr.io/second-hand-friends/kleinanzeigen-bot@sha256:36965fba070a100f86231fe0139a7212a0274b8a2f96b924df144a8098490ada

USER root
RUN apt-get update \
 && apt-get install --no-install-recommends -y python3 python3-aiohttp tini \
 && rm -rf /var/lib/apt/lists/*

COPY app/ /opt/addon/

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/bin/bash", "/opt/addon/start.sh"]
