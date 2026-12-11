# syntax=docker/dockerfile:1.7
# The tool runner for 2.9: the stock image of the main stack, plus Mountpoint for Amazon S3, so the
# tool runner can mount a session's s3_mount folders. AgentCore runs Linux arm64 only, and gives a
# container the FUSE device a mount needs only on platform version V2.
#
# The runner binary comes from common/tool_runner/bin/, as the named build context `runner`.

# 1. Fetch Mountpoint 1.25.0 and Debian bookworm's libfuse2 for arm64. Each download is refused
#    unless its SHA-256 is the one pinned here (the same pins as the tool runner bundle's
#    image/stage-mountpoint.py). This stage runs on the build machine's own platform, so the build
#    needs no arm64 emulation.
FROM --platform=$BUILDPLATFORM public.ecr.aws/docker/library/debian:bookworm-slim AS mountpoint
ADD --checksum=sha256:947b4f7f4df7378fb6e295b0851c88d172292d52b0f819fe24d90e590c4440b4 \
    https://s3.amazonaws.com/mountpoint-s3-release/1.25.0/arm64/mount-s3-1.25.0-arm64.tar.gz /tmp/mount-s3.tar.gz
ADD --checksum=sha256:fd2a5bdac871b182452bdd7657e483f1d61e0616f97ee6d4e9339782a4a6803f \
    https://deb.debian.org/debian/pool/main/f/fuse/libfuse2_2.9.9-6+b1_arm64.deb /tmp/libfuse2.deb
RUN mkdir -p /tmp/m /tmp/f /out/licenses/mountpoint-s3 /out/licenses/libfuse2 /out/workspace \
 && tar -xzf /tmp/mount-s3.tar.gz -C /tmp/m \
 && dpkg-deb -x /tmp/libfuse2.deb /tmp/f \
 && install -m 755 /tmp/m/bin/mount-s3 /out/mount-s3 \
 && install -m 644 /tmp/f/lib/aarch64-linux-gnu/libfuse.so.2.9.9 /out/libfuse.so.2 \
 && install -m 644 /tmp/m/LICENSE /tmp/m/NOTICE /tmp/m/THIRD_PARTY_LICENSES /out/licenses/mountpoint-s3/ \
 && install -m 644 /tmp/f/usr/share/doc/libfuse2/copyright /out/licenses/libfuse2/

# 2. The image: the same pinned Python base as the main stack's image.
FROM public.ecr.aws/docker/library/python:3.12.16-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

COPY --from=public.ecr.aws/amazonlinux/amazonlinux:2023 /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/certs/ca-certificates.crt
COPY --from=runner --chmod=755 cma-tool-runner-linux-arm64 /opt/cma/bin/cma-tool-runner
# mount-s3 mounts each s3_mount folder; libfuse.so.2 goes where the loader looks for it.
COPY --from=mountpoint /out/mount-s3 /usr/local/bin/mount-s3
COPY --from=mountpoint /out/libfuse.so.2 /usr/lib/aarch64-linux-gnu/libfuse.so.2
COPY --from=mountpoint /out/licenses/ /usr/share/doc/cma-mountpoint/
# The working directory and HOME, owned by the unprivileged user the tools run as.
COPY --from=mountpoint --chown=65534:65534 /out/workspace/ /mnt/workspace/
COPY --from=mountpoint --chown=65534:65534 /out/workspace/ /workspace/

ENV CMA_TOOL_RUNNER_BIND=0.0.0.0:8080
ENV HOME=/workspace
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
# Root, so the tool runner can mount the session's S3 folders. Before it runs anything for a
# session, it starts a separate mount process that stays root, then drops itself to 65534 for
# good; the mount process exits once the folders are mounted, so no tool runs as root.
USER 0:0
WORKDIR /workspace
EXPOSE 8080
ENTRYPOINT ["/opt/cma/bin/cma-tool-runner", "agentcore", "--tool-user=65534:65534"]
