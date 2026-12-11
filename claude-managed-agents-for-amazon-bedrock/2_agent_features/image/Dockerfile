# The stock CMA tool runner, as an AgentCore Runtime container, for the main stack's two runtimes.
# The same image as sample 2.1's. AgentCore runs Linux arm64 only; the CDK stack builds for it.
#
# The runner binary comes from common/tool_runner/bin/, which the CDK stack passes in as the
# named build context `runner`. Debian bookworm, because the binary is linked against its glibc.
# The Python image adds python3 and pip to bash and coreutils, so Claude can write and run
# scripts. It has no AWS CLI, git, jq or curl.
#
# The base is pinned to a version tag and its digest, so a rebuild gets the same base.
FROM public.ecr.aws/docker/library/python:3.12.16-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

# The tool runner's connection to CMA is TLS. Use Amazon Linux 2023's CA bundle.
COPY --from=public.ecr.aws/amazonlinux/amazonlinux:2023 /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt
COPY --from=runner --chmod=755 cma-tool-runner-linux-arm64 /opt/cma/bin/cma-tool-runner

# /mnt/workspace is the session's working directory; /workspace is HOME. Both belong to the
# unprivileged user the tools run as. On the runtime with session storage, AgentCore mounts the
# session's storage over /mnt/workspace.
RUN install -d -o 65534 -g 65534 /mnt/workspace /workspace

# AgentCore reaches the container on port 8080. Only InvokeAgentRuntime, signed with IAM, gets
# there; the tool runner itself dials out to CMA.
ENV CMA_TOOL_RUNNER_BIND=0.0.0.0:8080
ENV HOME=/workspace
# Keeps pip's upgrade notice out of Claude's tool output.
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
USER 65534:65534
WORKDIR /workspace
EXPOSE 8080
ENTRYPOINT ["/opt/cma/bin/cma-tool-runner", "agentcore"]
