# Standalone operator images; NOT the public HIVE app image.
FROM python:3.14.8-slim-bookworm@sha256:44e000a07b48bef1517a2b14adc93c17af728ca98858b5e24c6e1b18de1b2ef2 AS python-base
WORKDIR /opt/vault
ENV PYTHONUNBUFFERED=1
RUN groupadd --gid 10001 vault \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent vault

FROM python-base AS crypto
# hadolint ignore=DL3008
# Install serviced Debian security patches, not keys or production config.
USER root
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends gnupg openssl \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall --yes pip
COPY vault.py custody_client.py /opt/vault/
USER 10001:10001
STOPSIGNAL SIGTERM
# One-shot command image. Without an explicit job, no active service starts.
ENTRYPOINT ["python", "-I", "-B", "/opt/vault/vault.py"]

FROM python-base AS private-http-deps
COPY deployment/transport-requirements.txt /build/
RUN python -m pip install --disable-pip-version-check --no-cache-dir \
    --only-binary=:all: --require-hashes --target /build/deps \
    --requirement /build/transport-requirements.txt

FROM python-base AS private-owner-outbound-deps
COPY deployment/outbound-requirements.txt /build/
RUN python -m pip install --disable-pip-version-check --no-cache-dir \
    --only-binary=:all: --require-hashes --target /build/deps \
    --requirement /build/outbound-requirements.txt

FROM python-base AS transport-build
ARG TARGETARCH
COPY deployment/fetch_instabox.py /build/
RUN test "$TARGETARCH" = amd64 \
    && python -I -B /build/fetch_instabox.py

FROM crypto AS crypto-service
COPY --from=private-http-deps /build/deps /usr/local/lib/python3.14/site-packages/
COPY --from=private-owner-outbound-deps /build/deps /usr/local/lib/python3.14/site-packages/
COPY crypto_service.py ingestion_claims.py owner_delivery.py owner_delivery_evidence.py owner_outbound.py \
     owner_release.py browser_approval.py claim_client.py private_app.py provenance_attestation.py lifecycle_guard.py lifecycle_peer.py work_custody.py /opt/vault/
# This authenticated operator producer ingress is Koyeb Private only.
# No release route, signing key, InstaBox CLI, or provider credential here.
ENTRYPOINT ["python", "-I", "-B", "-m", "uvicorn", "--app-dir", "/opt/vault", \
            "--http", "h11", "--h11-max-incomplete-event-size", "8192", "--host", "0.0.0.0", "--port", "8000", \
            "--workers", "1", "--ws", "none", "--no-proxy-headers", "--no-access-log", \
            "--limit-concurrency", "8", "--timeout-keep-alive", "2", \
            "private_app:app"]

# Opt-in key bootstrap; use only the separate authorised crypto private service.
FROM crypto-service AS crypto-service-bootstrap
COPY crypto_bootstrap.py /opt/vault/
ENTRYPOINT ["python", "-I", "-B", "/opt/vault/crypto_bootstrap.py"]

FROM python-base AS transport
# hadolint ignore=DL3008
USER root
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall --yes pip \
    && install -d -m 0700 -o vault -g vault \
        /var/lib/vault-transport/spool /var/lib/vault-transport/state
COPY --from=transport-build /opt/instabox/0.8.837/instabox /opt/instabox/0.8.837/instabox
COPY --from=private-http-deps /build/deps /usr/local/lib/python3.14/site-packages/
COPY instabox_transport.py transport_service.py lifecycle_guard.py lifecycle_peer.py work_custody.py /opt/vault/
USER 10001:10001
STOPSIGNAL SIGTERM
# No public Koyeb route. Deployment must verify private-mesh reachability.
ENTRYPOINT ["python", "-I", "-B", "-m", "uvicorn", "--app-dir", "/opt/vault", \
            "--http", "h11", "--h11-max-incomplete-event-size", "8192", "--host", "0.0.0.0", "--port", "8000", \
            "--workers", "1", "--ws", "none", "--no-proxy-headers", "--no-access-log", \
            "--limit-concurrency", "8", "--timeout-keep-alive", "2", \
            "transport_service:app"]
