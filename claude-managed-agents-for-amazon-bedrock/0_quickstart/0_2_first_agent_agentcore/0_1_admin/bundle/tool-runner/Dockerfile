# The CMA tool runner, as an AgentCore Runtime container. AgentCore runs Linux ARM64 only.
#
# Copy-only on purpose: there is no RUN, so building it for arm64 on an x86 host needs no
# emulation. The binary next to this file is already compiled for aarch64.
#
# Debian bookworm because the binary is linked against its glibc. The Python image adds python3 and
# pip on top of bash and coreutils, so the agent can write and run scripts. It has no AWS CLI, git,
# or curl; build your own image if your agents need them.
FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.12-slim-bookworm

# The tool runner's connection back to CMA is TLS, and the slim image has no CA bundle of its own.
COPY --from=public.ecr.aws/amazonlinux/amazonlinux:2023 /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt
COPY --chown=65534:65534 cma-tool-runner /opt/cma/bin/cma-tool-runner
# The working directory of a session that names none. A runtime that mounts session storage at
# /mnt/workspace replaces this empty one.
COPY --chown=65534:65534 workspace/ /mnt/workspace/
COPY --chown=65534:65534 workspace/ /workspace/

# AgentCore reaches the container on 0.0.0.0:8080.
ENV CMA_TOOL_RUNNER_BIND=0.0.0.0:8080
ENV HOME=/workspace
# Keeps pip's upgrade notice out of the agent's tool output.
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
USER 65534:65534
WORKDIR /workspace
EXPOSE 8080
# The AgentCore mode: only InvokeAgentRuntime reaches this container's port.
ENTRYPOINT ["/opt/cma/bin/cma-tool-runner", "agentcore"]
