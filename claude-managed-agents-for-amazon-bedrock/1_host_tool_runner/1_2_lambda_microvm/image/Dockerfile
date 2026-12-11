# The tool runner container. CDK builds it from this folder and pushes it to Amazon ECR;
# the MicroVM image then starts FROM it. cma-tool-runner is copied
# into the build context at synth time (see infra/lib/microvm-stack.ts).
FROM --platform=linux/arm64 public.ecr.aws/docker/library/python:3.12-slim-bookworm

# The tool runner's connection to CMA is TLS. Use Amazon Linux 2023's CA bundle.
COPY --from=public.ecr.aws/amazonlinux/amazonlinux:2023 /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt
COPY --chown=65534:65534 cma-tool-runner /opt/cma/cma-tool-runner
COPY hook.py /opt/cma/hook.py
RUN mkdir -p /mnt/workspace && chown 65534:65534 /mnt/workspace

ENV HOME=/mnt/workspace PIP_DISABLE_PIP_VERSION_CHECK=1
# The model's bash commands run as this unprivileged user.
USER 65534:65534
WORKDIR /mnt/workspace
# Lambda calls the lifecycle hooks on this port, from inside the platform only.
EXPOSE 8080
ENTRYPOINT ["python3", "-u", "/opt/cma/hook.py"]
