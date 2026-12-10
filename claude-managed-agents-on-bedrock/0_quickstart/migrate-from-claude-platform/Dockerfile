# The tool runner image from the self-hosted guide ("Build the image"), with python3 added.
#
# Anthropic's cloud environment has python3. The guide's image has bash and Debian basics only, and the
# guide says to add the tools your agents need. Build `cma-tool-runner-local` first, as that guide shows,
# then build the two targets here:
#
#   docker build --target runner -t cma-examples-migrate-runner .   # the agent's tools run here
#   docker build --target check  -t cma-examples-migrate-check  .   # runs test_calc.py with pytest, after the session
#
# python3 is installed without recommended packages, so apt does not install Debian's ca-certificates
# over the CA bundle that the guide's image copies in.
FROM cma-tool-runner-local AS runner
USER root
RUN apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*
USER 65534:65534

# The check image is separate, so the agent's image has no pytest, as in the cookbook's environment.
FROM runner AS check
USER root
RUN apt-get update && apt-get install -y --no-install-recommends python3-pytest && rm -rf /var/lib/apt/lists/*
USER 65534:65534
