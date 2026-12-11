# The CMA tool runner in self-hosted mode, as a container. The CDK stack builds it for Linux arm64
# and pushes it to ECR. The same file is in 1.3 (ECS Fargate).
#
# The runner binary comes from common/tool_runner/bin/, which the stack passes in as the named build
# context `runner`. Debian bookworm, because the binary is linked against its glibc. The Python image
# adds python3 and pip to bash and coreutils, so Claude can write and run scripts.
FROM public.ecr.aws/docker/library/python:3.12.16-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

# The tool runner's connection to CMA is TLS. Use Amazon Linux 2023's CA bundle.
COPY --from=public.ecr.aws/amazonlinux/amazonlinux:2023 /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt
COPY --from=runner --chmod=755 cma-tool-runner-linux-arm64 /opt/cma/bin/cma-tool-runner

# /mnt/workspace is the session's working directory; /workspace is HOME. Both belong to the
# unprivileged user the tools run as.
RUN install -d -o 65534 -g 65534 /mnt/workspace /workspace

ENV HOME=/workspace
# Keeps pip's upgrade notice out of Claude's tool output.
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
USER 65534:65534
WORKDIR /mnt/workspace

# The host puts the session's activation in CMA_ACTIVATION (ECS and Kubernetes read it from a secret).
# This moves it onto the tool runner's stdin and unsets it first, so neither the runner nor the bash
# commands Claude runs inherit it. Self-hosted mode listens on nothing: the runner dials out to CMA.
ENTRYPOINT ["/bin/bash", "-c", "a=\"$CMA_ACTIVATION\"; unset CMA_ACTIVATION; exec /opt/cma/bin/cma-tool-runner self-hosted <<<\"$a\""]
