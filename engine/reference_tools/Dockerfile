# One image per reference tool (SPEC §7.7, ADR-0083): the tool base image, the ref_tools code and the tool's
# manifest at /dcs/manifest.json, where the registry reads it from the layers (plan D2). From the repository root:
#
#   docker build -f infra/docker/tool.Dockerfile -t dcs-pis/tool-base:local .
#   docker build --build-arg TOOL=echo -t dcs-pis/tool-ref-echo:0.1.0 engine/reference_tools
#
# TOOL is the part of the tool ID after "ref." (echo, revenue_by_month); the tag carries the manifest's version.
ARG BASE=dcs-pis/tool-base:local
FROM ${BASE}
ARG TOOL
COPY src/ref_tools /opt/tool/ref_tools
COPY src/ref_tools/manifests/ref.${TOOL}.json /dcs/manifest.json
ENV DCS_TOOL_MODULE=ref_tools.${TOOL}
