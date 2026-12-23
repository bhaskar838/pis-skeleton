"""The database layer of the Connector SDK (ADR-0152): ``DatabaseConnector`` reads a SQL engine's tables over
SQLAlchemy Core, in sessions that can change nothing.

``naming`` gives each table its stream name, ``discovery`` finds tables, keys and cursor candidates, ``statements``
builds the only statements sent (``SELECT``), ``values`` writes a database value as DCS keeps it. Only this package
imports SQLAlchemy: a REST connector never loads it (import-linter, P4 D3)."""
