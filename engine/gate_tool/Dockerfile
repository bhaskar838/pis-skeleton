ARG BASE=dcs-pis/tool-base:local
FROM ${BASE}
COPY acme_tools /opt/tool/acme_tools
COPY manifest.json /dcs/manifest.json
ENV DCS_TOOL_MODULE=acme_tools.membership_plans
