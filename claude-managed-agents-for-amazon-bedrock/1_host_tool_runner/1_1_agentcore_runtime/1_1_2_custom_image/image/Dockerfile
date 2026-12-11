# Your own CMA tool runner image: the stock one from 1.1.1, plus what your agents need. AgentCore
# runs Linux arm64 only; the CDK stack builds for it.
#
# The runner binary comes from common/tool_runner/bin/, which the CDK stack passes in as the
# named build context `runner`. Everything else is in this folder.

# ---------- The stock tool runner, the same as 1.1.1's image/Dockerfile ----------
FROM public.ecr.aws/docker/library/python:3.12.16-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
COPY --from=public.ecr.aws/amazonlinux/amazonlinux:2023 /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt
COPY --from=runner --chmod=755 cma-tool-runner-linux-arm64 /opt/cma/bin/cma-tool-runner
RUN install -d -o 65534 -g 65534 /mnt/workspace /workspace

# ---------- Your additions. Install as root; the tools run as 65534 below ----------
# A package from the distribution.
RUN apt-get update \
 && apt-get install -y --no-install-recommends jq \
 && rm -rf /var/lib/apt/lists/*

# A small company CLI and the data it reads. Claude can only run it because it is in the image.
COPY --chmod=755 order-lookup /opt/acme/bin/order-lookup
COPY orders.json /opt/acme/data/orders.json
ENV PATH=/opt/acme/bin:$PATH

# ---------- How the stock tool runner starts. Keep this, or the runner won't connect ----------
ENV CMA_TOOL_RUNNER_BIND=0.0.0.0:8080
ENV HOME=/workspace
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
USER 65534:65534
WORKDIR /workspace
EXPOSE 8080
ENTRYPOINT ["/opt/cma/bin/cma-tool-runner", "agentcore"]
