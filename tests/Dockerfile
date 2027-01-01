ARG VERSION=24.04
FROM ubuntu:${VERSION}
ARG CORE=2.19.9
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        acl apache2-utils ca-certificates cron iproute2 jq lz4 nginx openssl \
        python3-toml python3-venv python3-yaml rclone ssl-cert sudo tar \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/tests \
    && /opt/tests/bin/pip install --no-cache-dir "ansible-core==${CORE}" toml \
    && /opt/tests/bin/ansible-galaxy collection install ansible.posix:2.2.2 community.general:14.1.0
ENV PATH="/opt/tests/bin:${PATH}"
WORKDIR /review
