# The CMA tool runner image with python3, a venv with pandas, and git.
#
# This builds on the image you made from the tool runner bundle (account setup, Step 3, or the self-hosted
# guide's "Build the image") instead of copying the bundle's Dockerfile. Point BASE at that image. The base runs
# nothing at build time; this file does (apt-get, pip), so on an x86 machine the arm64 build for AgentCore needs
# QEMU emulation (Docker Desktop has it).
#
#   docker build --build-arg BASE=cma-tool-runner -t cma-tool-runner-python .
ARG BASE=cma-tool-runner
FROM ${BASE} AS base

FROM ${BASE}
USER root

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv git \
 && rm -rf /var/lib/apt/lists/*

# Debian marks its python3 as externally managed, so pip installs into a venv, first on PATH.
COPY image-requirements.txt /opt/venv-requirements.txt
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check -r /opt/venv-requirements.txt
ENV PATH=/opt/venv/bin:$PATH

# The CA bundle. python3-venv needs Debian's ca-certificates package, even with --no-install-recommends.
# Installing it rewrote /etc/ssl/certs/ca-certificates.crt and added a link per Debian root, which OpenSSL-based
# tools such as python3 also trust. Delete the links and copy the base image's bundle (Amazon Linux 2023's) back,
# so the image trusts what the base trusts. Keep these two lines after every apt-get line.
RUN find /etc/ssl/certs -type l -delete
COPY --from=base /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt

# Back to the unprivileged user the base image runs the tool runner as.
USER 65534:65534
