"""Bridge Protocol v1 (``contracts/bridge/v1/bridge.proto``, ADR-0157): the messages the acquire worker writes as jobs
and reads as their results. ``v1.bridge_pb2`` is generated (``make codegen``).

The relay and the agent check every message against the contract's rules; this code only builds and reads them. It needs
``protobuf``: a package that imports it depends on ``dcs-contracts[bridge]``, so no tool image carries it.
"""
