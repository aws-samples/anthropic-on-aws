# The tool runner image with python3 and the anthropic SDK, for an agent whose commands call the CMA API.
#
# It builds on the image from 1_infrastructure/custom-tool-runner-image (python3 in /opt/venv, first on PATH), which builds
# on the image from the tool runner bundle. Point BASE at that image:
#
#   docker build --build-arg BASE=cma-tool-runner-python -t cma-tool-runner-builder .
ARG BASE=cma-tool-runner-python
FROM ${BASE}
USER root
RUN /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check "anthropic[bedrock]==2.17.0"
# Back to the unprivileged user the base image runs the tool runner as.
USER 65534:65534
