# The E2E journey's fixture tool (P3-T16, P3-T8b2) on the tool base image. From the repository root:
#
#   docker build -f tests/e2e/tools/showcase/Dockerfile --build-arg BASE=dcs-pis/tool-base:local .
#
# scripts/push_tools.sh builds, pushes and signs it when given this folder.
ARG BASE=dcs-pis/tool-base:local
FROM ${BASE}
COPY tests/e2e/tools/showcase/showcase.py /opt/tool/showcase.py
COPY contracts/examples/insight_result.v1.json /opt/tool/insight_result.v1.json
COPY tests/e2e/tools/showcase/manifest.json /dcs/manifest.json
ENV DCS_TOOL_MODULE=showcase
