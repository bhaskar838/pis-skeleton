# The sandbox security suite's hostile tool (P3-T14), built as any tool is: the tool base image, its module and its
# manifest at /dcs/manifest.json. test_tool_sandbox.py builds it with BASE set to the base image it just built.
ARG BASE=dcs-pis/tool-base:local
FROM ${BASE}
COPY sec_hostile.py /opt/tool/sec_hostile.py
COPY manifest.json /dcs/manifest.json
ENV DCS_TOOL_MODULE=sec_hostile
