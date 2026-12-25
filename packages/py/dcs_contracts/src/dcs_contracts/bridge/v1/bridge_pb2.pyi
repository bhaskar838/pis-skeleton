import datetime

from google.protobuf import duration_pb2 as _duration_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class PairRefusalReason(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    PAIR_REFUSAL_REASON_UNSPECIFIED: _ClassVar[PairRefusalReason]
    PAIR_REFUSAL_REASON_CODE_NOT_VALID: _ClassVar[PairRefusalReason]
    PAIR_REFUSAL_REASON_TOO_MANY_TRIES: _ClassVar[PairRefusalReason]
    PAIR_REFUSAL_REASON_REQUEST_NOT_VALID: _ClassVar[PairRefusalReason]
    PAIR_REFUSAL_REASON_AGENT_TOO_OLD: _ClassVar[PairRefusalReason]

class OperatingSystem(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    OPERATING_SYSTEM_UNSPECIFIED: _ClassVar[OperatingSystem]
    OPERATING_SYSTEM_WINDOWS: _ClassVar[OperatingSystem]
    OPERATING_SYSTEM_LINUX: _ClassVar[OperatingSystem]

class Architecture(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    ARCHITECTURE_UNSPECIFIED: _ClassVar[Architecture]
    ARCHITECTURE_AMD64: _ClassVar[Architecture]
    ARCHITECTURE_ARM64: _ClassVar[Architecture]

class Weekday(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    WEEKDAY_UNSPECIFIED: _ClassVar[Weekday]
    WEEKDAY_MONDAY: _ClassVar[Weekday]
    WEEKDAY_TUESDAY: _ClassVar[Weekday]
    WEEKDAY_WEDNESDAY: _ClassVar[Weekday]
    WEEKDAY_THURSDAY: _ClassVar[Weekday]
    WEEKDAY_FRIDAY: _ClassVar[Weekday]
    WEEKDAY_SATURDAY: _ClassVar[Weekday]
    WEEKDAY_SUNDAY: _ClassVar[Weekday]

class Adapter(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    ADAPTER_UNSPECIFIED: _ClassVar[Adapter]
    ADAPTER_TALLY: _ClassVar[Adapter]
    ADAPTER_SQL: _ClassVar[Adapter]
    ADAPTER_ODBC: _ClassVar[Adapter]
    ADAPTER_FILES: _ClassVar[Adapter]
    ADAPTER_REPORT_SPOOL: _ClassVar[Adapter]

class DatabaseEngine(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DATABASE_ENGINE_UNSPECIFIED: _ClassVar[DatabaseEngine]
    DATABASE_ENGINE_POSTGRES: _ClassVar[DatabaseEngine]
    DATABASE_ENGINE_MYSQL: _ClassVar[DatabaseEngine]
    DATABASE_ENGINE_MARIADB: _ClassVar[DatabaseEngine]
    DATABASE_ENGINE_MSSQL: _ClassVar[DatabaseEngine]
    DATABASE_ENGINE_ORACLE: _ClassVar[DatabaseEngine]

class ResourceState(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RESOURCE_STATE_UNSPECIFIED: _ClassVar[ResourceState]
    RESOURCE_STATE_UNKNOWN: _ClassVar[ResourceState]
    RESOURCE_STATE_READY: _ClassVar[ResourceState]
    RESOURCE_STATE_UNREACHABLE: _ClassVar[ResourceState]
    RESOURCE_STATE_UNAUTHORIZED: _ClassVar[ResourceState]
    RESOURCE_STATE_DRIVER_MISSING: _ClassVar[ResourceState]

class DisconnectReason(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    DISCONNECT_REASON_UNSPECIFIED: _ClassVar[DisconnectReason]
    DISCONNECT_REASON_REVOKED: _ClassVar[DisconnectReason]
    DISCONNECT_REASON_REPLACED: _ClassVar[DisconnectReason]
    DISCONNECT_REASON_DRAINING: _ClassVar[DisconnectReason]
    DISCONNECT_REASON_AGENT_TOO_OLD: _ClassVar[DisconnectReason]
    DISCONNECT_REASON_PROTOCOL_ERROR: _ClassVar[DisconnectReason]
    DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE: _ClassVar[DisconnectReason]

class TallyMaster(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    TALLY_MASTER_UNSPECIFIED: _ClassVar[TallyMaster]
    TALLY_MASTER_GROUPS: _ClassVar[TallyMaster]
    TALLY_MASTER_LEDGERS: _ClassVar[TallyMaster]
    TALLY_MASTER_STOCK_GROUPS: _ClassVar[TallyMaster]
    TALLY_MASTER_STOCK_ITEMS: _ClassVar[TallyMaster]
    TALLY_MASTER_UNITS: _ClassVar[TallyMaster]
    TALLY_MASTER_GODOWNS: _ClassVar[TallyMaster]
    TALLY_MASTER_COST_CENTRES: _ClassVar[TallyMaster]
    TALLY_MASTER_VOUCHER_TYPES: _ClassVar[TallyMaster]
    TALLY_MASTER_CURRENCIES: _ClassVar[TallyMaster]

class Compression(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    COMPRESSION_UNSPECIFIED: _ClassVar[Compression]
    COMPRESSION_NONE: _ClassVar[Compression]
    COMPRESSION_ZSTD: _ClassVar[Compression]

class JobOutcome(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    JOB_OUTCOME_UNSPECIFIED: _ClassVar[JobOutcome]
    JOB_OUTCOME_SUCCEEDED: _ClassVar[JobOutcome]
    JOB_OUTCOME_PARTIAL: _ClassVar[JobOutcome]
    JOB_OUTCOME_FAILED: _ClassVar[JobOutcome]
    JOB_OUTCOME_CANCELLED: _ClassVar[JobOutcome]
    JOB_OUTCOME_UNCHANGED: _ClassVar[JobOutcome]

class JobReason(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    JOB_REASON_UNSPECIFIED: _ClassVar[JobReason]
    JOB_REASON_UNSUPPORTED: _ClassVar[JobReason]
    JOB_REASON_NOT_VALID: _ClassVar[JobReason]
    JOB_REASON_RESOURCE_NOT_OFFERED: _ClassVar[JobReason]
    JOB_REASON_PAUSED: _ClassVar[JobReason]
    JOB_REASON_DEADLINE_PASSED: _ClassVar[JobReason]
    JOB_REASON_SPOOL_FULL: _ClassVar[JobReason]
    JOB_REASON_UNREACHABLE: _ClassVar[JobReason]
    JOB_REASON_UNAUTHORIZED: _ClassVar[JobReason]
    JOB_REASON_DRIVER_MISSING: _ClassVar[JobReason]
    JOB_REASON_TIMED_OUT: _ClassVar[JobReason]
    JOB_REASON_SOURCE_ERROR: _ClassVar[JobReason]
    JOB_REASON_COMPANY_NOT_LOADED: _ClassVar[JobReason]
    JOB_REASON_TABLE_NOT_FOUND: _ClassVar[JobReason]
    JOB_REASON_TABLE_TOO_LARGE: _ClassVar[JobReason]
    JOB_REASON_KEY_NOT_UNIQUE: _ClassVar[JobReason]
    JOB_REASON_FILE_TOO_LARGE: _ClassVar[JobReason]
    JOB_REASON_TOO_MANY_FILES: _ClassVar[JobReason]
    JOB_REASON_AGENT_ERROR: _ClassVar[JobReason]

class CursorKind(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    CURSOR_KIND_UNSPECIFIED: _ClassVar[CursorKind]
    CURSOR_KIND_INTEGER: _ClassVar[CursorKind]
    CURSOR_KIND_NUMBER: _ClassVar[CursorKind]
    CURSOR_KIND_DATETIME: _ClassVar[CursorKind]
    CURSOR_KIND_STRING: _ClassVar[CursorKind]

class UpdatePhase(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    UPDATE_PHASE_UNSPECIFIED: _ClassVar[UpdatePhase]
    UPDATE_PHASE_WAITING: _ClassVar[UpdatePhase]
    UPDATE_PHASE_INSTALLED: _ClassVar[UpdatePhase]
    UPDATE_PHASE_ROLLED_BACK: _ClassVar[UpdatePhase]
    UPDATE_PHASE_REFUSED_SIGNATURE: _ClassVar[UpdatePhase]
    UPDATE_PHASE_REFUSED_HASH: _ClassVar[UpdatePhase]
    UPDATE_PHASE_REFUSED_DOWNGRADE: _ClassVar[UpdatePhase]
    UPDATE_PHASE_DOWNLOAD_FAILED: _ClassVar[UpdatePhase]
PAIR_REFUSAL_REASON_UNSPECIFIED: PairRefusalReason
PAIR_REFUSAL_REASON_CODE_NOT_VALID: PairRefusalReason
PAIR_REFUSAL_REASON_TOO_MANY_TRIES: PairRefusalReason
PAIR_REFUSAL_REASON_REQUEST_NOT_VALID: PairRefusalReason
PAIR_REFUSAL_REASON_AGENT_TOO_OLD: PairRefusalReason
OPERATING_SYSTEM_UNSPECIFIED: OperatingSystem
OPERATING_SYSTEM_WINDOWS: OperatingSystem
OPERATING_SYSTEM_LINUX: OperatingSystem
ARCHITECTURE_UNSPECIFIED: Architecture
ARCHITECTURE_AMD64: Architecture
ARCHITECTURE_ARM64: Architecture
WEEKDAY_UNSPECIFIED: Weekday
WEEKDAY_MONDAY: Weekday
WEEKDAY_TUESDAY: Weekday
WEEKDAY_WEDNESDAY: Weekday
WEEKDAY_THURSDAY: Weekday
WEEKDAY_FRIDAY: Weekday
WEEKDAY_SATURDAY: Weekday
WEEKDAY_SUNDAY: Weekday
ADAPTER_UNSPECIFIED: Adapter
ADAPTER_TALLY: Adapter
ADAPTER_SQL: Adapter
ADAPTER_ODBC: Adapter
ADAPTER_FILES: Adapter
ADAPTER_REPORT_SPOOL: Adapter
DATABASE_ENGINE_UNSPECIFIED: DatabaseEngine
DATABASE_ENGINE_POSTGRES: DatabaseEngine
DATABASE_ENGINE_MYSQL: DatabaseEngine
DATABASE_ENGINE_MARIADB: DatabaseEngine
DATABASE_ENGINE_MSSQL: DatabaseEngine
DATABASE_ENGINE_ORACLE: DatabaseEngine
RESOURCE_STATE_UNSPECIFIED: ResourceState
RESOURCE_STATE_UNKNOWN: ResourceState
RESOURCE_STATE_READY: ResourceState
RESOURCE_STATE_UNREACHABLE: ResourceState
RESOURCE_STATE_UNAUTHORIZED: ResourceState
RESOURCE_STATE_DRIVER_MISSING: ResourceState
DISCONNECT_REASON_UNSPECIFIED: DisconnectReason
DISCONNECT_REASON_REVOKED: DisconnectReason
DISCONNECT_REASON_REPLACED: DisconnectReason
DISCONNECT_REASON_DRAINING: DisconnectReason
DISCONNECT_REASON_AGENT_TOO_OLD: DisconnectReason
DISCONNECT_REASON_PROTOCOL_ERROR: DisconnectReason
DISCONNECT_REASON_ORGANISATION_NOT_ACTIVE: DisconnectReason
TALLY_MASTER_UNSPECIFIED: TallyMaster
TALLY_MASTER_GROUPS: TallyMaster
TALLY_MASTER_LEDGERS: TallyMaster
TALLY_MASTER_STOCK_GROUPS: TallyMaster
TALLY_MASTER_STOCK_ITEMS: TallyMaster
TALLY_MASTER_UNITS: TallyMaster
TALLY_MASTER_GODOWNS: TallyMaster
TALLY_MASTER_COST_CENTRES: TallyMaster
TALLY_MASTER_VOUCHER_TYPES: TallyMaster
TALLY_MASTER_CURRENCIES: TallyMaster
COMPRESSION_UNSPECIFIED: Compression
COMPRESSION_NONE: Compression
COMPRESSION_ZSTD: Compression
JOB_OUTCOME_UNSPECIFIED: JobOutcome
JOB_OUTCOME_SUCCEEDED: JobOutcome
JOB_OUTCOME_PARTIAL: JobOutcome
JOB_OUTCOME_FAILED: JobOutcome
JOB_OUTCOME_CANCELLED: JobOutcome
JOB_OUTCOME_UNCHANGED: JobOutcome
JOB_REASON_UNSPECIFIED: JobReason
JOB_REASON_UNSUPPORTED: JobReason
JOB_REASON_NOT_VALID: JobReason
JOB_REASON_RESOURCE_NOT_OFFERED: JobReason
JOB_REASON_PAUSED: JobReason
JOB_REASON_DEADLINE_PASSED: JobReason
JOB_REASON_SPOOL_FULL: JobReason
JOB_REASON_UNREACHABLE: JobReason
JOB_REASON_UNAUTHORIZED: JobReason
JOB_REASON_DRIVER_MISSING: JobReason
JOB_REASON_TIMED_OUT: JobReason
JOB_REASON_SOURCE_ERROR: JobReason
JOB_REASON_COMPANY_NOT_LOADED: JobReason
JOB_REASON_TABLE_NOT_FOUND: JobReason
JOB_REASON_TABLE_TOO_LARGE: JobReason
JOB_REASON_KEY_NOT_UNIQUE: JobReason
JOB_REASON_FILE_TOO_LARGE: JobReason
JOB_REASON_TOO_MANY_FILES: JobReason
JOB_REASON_AGENT_ERROR: JobReason
CURSOR_KIND_UNSPECIFIED: CursorKind
CURSOR_KIND_INTEGER: CursorKind
CURSOR_KIND_NUMBER: CursorKind
CURSOR_KIND_DATETIME: CursorKind
CURSOR_KIND_STRING: CursorKind
UPDATE_PHASE_UNSPECIFIED: UpdatePhase
UPDATE_PHASE_WAITING: UpdatePhase
UPDATE_PHASE_INSTALLED: UpdatePhase
UPDATE_PHASE_ROLLED_BACK: UpdatePhase
UPDATE_PHASE_REFUSED_SIGNATURE: UpdatePhase
UPDATE_PHASE_REFUSED_HASH: UpdatePhase
UPDATE_PHASE_REFUSED_DOWNGRADE: UpdatePhase
UPDATE_PHASE_DOWNLOAD_FAILED: UpdatePhase

class PairRequest(_message.Message):
    __slots__ = ("pairing_code", "csr_der", "host", "agent_version")
    PAIRING_CODE_FIELD_NUMBER: _ClassVar[int]
    CSR_DER_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    AGENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    pairing_code: str
    csr_der: bytes
    host: Host
    agent_version: str
    def __init__(self, pairing_code: _Optional[str] = ..., csr_der: _Optional[bytes] = ..., host: _Optional[_Union[Host, _Mapping]] = ..., agent_version: _Optional[str] = ...) -> None: ...

class PairResponse(_message.Message):
    __slots__ = ("agent_id", "organisation_name", "certificate")
    AGENT_ID_FIELD_NUMBER: _ClassVar[int]
    ORGANISATION_NAME_FIELD_NUMBER: _ClassVar[int]
    CERTIFICATE_FIELD_NUMBER: _ClassVar[int]
    agent_id: str
    organisation_name: str
    certificate: Certificate
    def __init__(self, agent_id: _Optional[str] = ..., organisation_name: _Optional[str] = ..., certificate: _Optional[_Union[Certificate, _Mapping]] = ...) -> None: ...

class PairRefusal(_message.Message):
    __slots__ = ("reason", "retry_after")
    REASON_FIELD_NUMBER: _ClassVar[int]
    RETRY_AFTER_FIELD_NUMBER: _ClassVar[int]
    reason: PairRefusalReason
    retry_after: _duration_pb2.Duration
    def __init__(self, reason: _Optional[_Union[PairRefusalReason, str]] = ..., retry_after: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ...) -> None: ...

class Certificate(_message.Message):
    __slots__ = ("chain_der", "not_after")
    CHAIN_DER_FIELD_NUMBER: _ClassVar[int]
    NOT_AFTER_FIELD_NUMBER: _ClassVar[int]
    chain_der: _containers.RepeatedScalarFieldContainer[bytes]
    not_after: _timestamp_pb2.Timestamp
    def __init__(self, chain_der: _Optional[_Iterable[bytes]] = ..., not_after: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class Host(_message.Message):
    __slots__ = ("hostname", "os", "architecture", "os_version")
    HOSTNAME_FIELD_NUMBER: _ClassVar[int]
    OS_FIELD_NUMBER: _ClassVar[int]
    ARCHITECTURE_FIELD_NUMBER: _ClassVar[int]
    OS_VERSION_FIELD_NUMBER: _ClassVar[int]
    hostname: str
    os: OperatingSystem
    architecture: Architecture
    os_version: str
    def __init__(self, hostname: _Optional[str] = ..., os: _Optional[_Union[OperatingSystem, str]] = ..., architecture: _Optional[_Union[Architecture, str]] = ..., os_version: _Optional[str] = ...) -> None: ...

class ConnectRequest(_message.Message):
    __slots__ = ("hello", "heartbeat", "inventory", "job_accepted", "chunk", "job_finished", "renew_certificate", "update_status")
    HELLO_FIELD_NUMBER: _ClassVar[int]
    HEARTBEAT_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    JOB_ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    CHUNK_FIELD_NUMBER: _ClassVar[int]
    JOB_FINISHED_FIELD_NUMBER: _ClassVar[int]
    RENEW_CERTIFICATE_FIELD_NUMBER: _ClassVar[int]
    UPDATE_STATUS_FIELD_NUMBER: _ClassVar[int]
    hello: Hello
    heartbeat: Heartbeat
    inventory: Inventory
    job_accepted: JobAccepted
    chunk: Chunk
    job_finished: JobFinished
    renew_certificate: RenewCertificate
    update_status: UpdateStatus
    def __init__(self, hello: _Optional[_Union[Hello, _Mapping]] = ..., heartbeat: _Optional[_Union[Heartbeat, _Mapping]] = ..., inventory: _Optional[_Union[Inventory, _Mapping]] = ..., job_accepted: _Optional[_Union[JobAccepted, _Mapping]] = ..., chunk: _Optional[_Union[Chunk, _Mapping]] = ..., job_finished: _Optional[_Union[JobFinished, _Mapping]] = ..., renew_certificate: _Optional[_Union[RenewCertificate, _Mapping]] = ..., update_status: _Optional[_Union[UpdateStatus, _Mapping]] = ...) -> None: ...

class ConnectResponse(_message.Message):
    __slots__ = ("welcome", "policy", "job", "cancel_job", "chunk_ack", "job_closed", "certificate", "update_offer", "disconnect", "withdraw_update")
    WELCOME_FIELD_NUMBER: _ClassVar[int]
    POLICY_FIELD_NUMBER: _ClassVar[int]
    JOB_FIELD_NUMBER: _ClassVar[int]
    CANCEL_JOB_FIELD_NUMBER: _ClassVar[int]
    CHUNK_ACK_FIELD_NUMBER: _ClassVar[int]
    JOB_CLOSED_FIELD_NUMBER: _ClassVar[int]
    CERTIFICATE_FIELD_NUMBER: _ClassVar[int]
    UPDATE_OFFER_FIELD_NUMBER: _ClassVar[int]
    DISCONNECT_FIELD_NUMBER: _ClassVar[int]
    WITHDRAW_UPDATE_FIELD_NUMBER: _ClassVar[int]
    welcome: Welcome
    policy: Policy
    job: Job
    cancel_job: CancelJob
    chunk_ack: ChunkAck
    job_closed: JobClosed
    certificate: Certificate
    update_offer: UpdateOffer
    disconnect: Disconnect
    withdraw_update: WithdrawUpdate
    def __init__(self, welcome: _Optional[_Union[Welcome, _Mapping]] = ..., policy: _Optional[_Union[Policy, _Mapping]] = ..., job: _Optional[_Union[Job, _Mapping]] = ..., cancel_job: _Optional[_Union[CancelJob, _Mapping]] = ..., chunk_ack: _Optional[_Union[ChunkAck, _Mapping]] = ..., job_closed: _Optional[_Union[JobClosed, _Mapping]] = ..., certificate: _Optional[_Union[Certificate, _Mapping]] = ..., update_offer: _Optional[_Union[UpdateOffer, _Mapping]] = ..., disconnect: _Optional[_Union[Disconnect, _Mapping]] = ..., withdraw_update: _Optional[_Union[WithdrawUpdate, _Mapping]] = ...) -> None: ...

class Hello(_message.Message):
    __slots__ = ("protocol_minor", "agent_version", "host", "inventory", "held_jobs")
    PROTOCOL_MINOR_FIELD_NUMBER: _ClassVar[int]
    AGENT_VERSION_FIELD_NUMBER: _ClassVar[int]
    HOST_FIELD_NUMBER: _ClassVar[int]
    INVENTORY_FIELD_NUMBER: _ClassVar[int]
    HELD_JOBS_FIELD_NUMBER: _ClassVar[int]
    protocol_minor: int
    agent_version: str
    host: Host
    inventory: Inventory
    held_jobs: _containers.RepeatedCompositeFieldContainer[HeldJob]
    def __init__(self, protocol_minor: _Optional[int] = ..., agent_version: _Optional[str] = ..., host: _Optional[_Union[Host, _Mapping]] = ..., inventory: _Optional[_Union[Inventory, _Mapping]] = ..., held_jobs: _Optional[_Iterable[_Union[HeldJob, _Mapping]]] = ...) -> None: ...

class HeldJob(_message.Message):
    __slots__ = ("job_id", "attempt")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ...) -> None: ...

class Welcome(_message.Message):
    __slots__ = ("agent_id", "organisation_name", "policy", "relay_time")
    AGENT_ID_FIELD_NUMBER: _ClassVar[int]
    ORGANISATION_NAME_FIELD_NUMBER: _ClassVar[int]
    POLICY_FIELD_NUMBER: _ClassVar[int]
    RELAY_TIME_FIELD_NUMBER: _ClassVar[int]
    agent_id: str
    organisation_name: str
    policy: Policy
    relay_time: _timestamp_pb2.Timestamp
    def __init__(self, agent_id: _Optional[str] = ..., organisation_name: _Optional[str] = ..., policy: _Optional[_Union[Policy, _Mapping]] = ..., relay_time: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class Policy(_message.Message):
    __slots__ = ("heartbeat_every", "cpu_percent", "spool_max_bytes", "unacknowledged_chunks", "time_zone", "business_hours", "maintenance_window", "update_trial", "update_patience")
    HEARTBEAT_EVERY_FIELD_NUMBER: _ClassVar[int]
    CPU_PERCENT_FIELD_NUMBER: _ClassVar[int]
    SPOOL_MAX_BYTES_FIELD_NUMBER: _ClassVar[int]
    UNACKNOWLEDGED_CHUNKS_FIELD_NUMBER: _ClassVar[int]
    TIME_ZONE_FIELD_NUMBER: _ClassVar[int]
    BUSINESS_HOURS_FIELD_NUMBER: _ClassVar[int]
    MAINTENANCE_WINDOW_FIELD_NUMBER: _ClassVar[int]
    UPDATE_TRIAL_FIELD_NUMBER: _ClassVar[int]
    UPDATE_PATIENCE_FIELD_NUMBER: _ClassVar[int]
    heartbeat_every: _duration_pb2.Duration
    cpu_percent: int
    spool_max_bytes: int
    unacknowledged_chunks: int
    time_zone: str
    business_hours: _containers.RepeatedCompositeFieldContainer[Hours]
    maintenance_window: Hours
    update_trial: _duration_pb2.Duration
    update_patience: _duration_pb2.Duration
    def __init__(self, heartbeat_every: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ..., cpu_percent: _Optional[int] = ..., spool_max_bytes: _Optional[int] = ..., unacknowledged_chunks: _Optional[int] = ..., time_zone: _Optional[str] = ..., business_hours: _Optional[_Iterable[_Union[Hours, _Mapping]]] = ..., maintenance_window: _Optional[_Union[Hours, _Mapping]] = ..., update_trial: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ..., update_patience: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ...) -> None: ...

class Hours(_message.Message):
    __slots__ = ("days", "start_minute", "end_minute")
    DAYS_FIELD_NUMBER: _ClassVar[int]
    START_MINUTE_FIELD_NUMBER: _ClassVar[int]
    END_MINUTE_FIELD_NUMBER: _ClassVar[int]
    days: _containers.RepeatedScalarFieldContainer[Weekday]
    start_minute: int
    end_minute: int
    def __init__(self, days: _Optional[_Iterable[_Union[Weekday, str]]] = ..., start_minute: _Optional[int] = ..., end_minute: _Optional[int] = ...) -> None: ...

class Heartbeat(_message.Message):
    __slots__ = ("paused", "running_jobs", "spool_bytes")
    PAUSED_FIELD_NUMBER: _ClassVar[int]
    RUNNING_JOBS_FIELD_NUMBER: _ClassVar[int]
    SPOOL_BYTES_FIELD_NUMBER: _ClassVar[int]
    paused: bool
    running_jobs: int
    spool_bytes: int
    def __init__(self, paused: _Optional[bool] = ..., running_jobs: _Optional[int] = ..., spool_bytes: _Optional[int] = ...) -> None: ...

class Inventory(_message.Message):
    __slots__ = ("resources",)
    RESOURCES_FIELD_NUMBER: _ClassVar[int]
    resources: _containers.RepeatedCompositeFieldContainer[Resource]
    def __init__(self, resources: _Optional[_Iterable[_Union[Resource, _Mapping]]] = ...) -> None: ...

class Resource(_message.Message):
    __slots__ = ("resource_id", "adapter", "label", "state", "engine")
    RESOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    ADAPTER_FIELD_NUMBER: _ClassVar[int]
    LABEL_FIELD_NUMBER: _ClassVar[int]
    STATE_FIELD_NUMBER: _ClassVar[int]
    ENGINE_FIELD_NUMBER: _ClassVar[int]
    resource_id: str
    adapter: Adapter
    label: str
    state: ResourceState
    engine: DatabaseEngine
    def __init__(self, resource_id: _Optional[str] = ..., adapter: _Optional[_Union[Adapter, str]] = ..., label: _Optional[str] = ..., state: _Optional[_Union[ResourceState, str]] = ..., engine: _Optional[_Union[DatabaseEngine, str]] = ...) -> None: ...

class RenewCertificate(_message.Message):
    __slots__ = ("csr_der",)
    CSR_DER_FIELD_NUMBER: _ClassVar[int]
    csr_der: bytes
    def __init__(self, csr_der: _Optional[bytes] = ...) -> None: ...

class Disconnect(_message.Message):
    __slots__ = ("reason", "retry_after")
    REASON_FIELD_NUMBER: _ClassVar[int]
    RETRY_AFTER_FIELD_NUMBER: _ClassVar[int]
    reason: DisconnectReason
    retry_after: _duration_pb2.Duration
    def __init__(self, reason: _Optional[_Union[DisconnectReason, str]] = ..., retry_after: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ...) -> None: ...

class Job(_message.Message):
    __slots__ = ("job_id", "attempt", "resource_id", "deadline", "run_now", "hold_until", "list_tally_companies", "export_tally", "discover_tables", "read_table", "collect_files")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    RESOURCE_ID_FIELD_NUMBER: _ClassVar[int]
    DEADLINE_FIELD_NUMBER: _ClassVar[int]
    RUN_NOW_FIELD_NUMBER: _ClassVar[int]
    HOLD_UNTIL_FIELD_NUMBER: _ClassVar[int]
    LIST_TALLY_COMPANIES_FIELD_NUMBER: _ClassVar[int]
    EXPORT_TALLY_FIELD_NUMBER: _ClassVar[int]
    DISCOVER_TABLES_FIELD_NUMBER: _ClassVar[int]
    READ_TABLE_FIELD_NUMBER: _ClassVar[int]
    COLLECT_FILES_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    resource_id: str
    deadline: _timestamp_pb2.Timestamp
    run_now: bool
    hold_until: _timestamp_pb2.Timestamp
    list_tally_companies: ListTallyCompanies
    export_tally: ExportTally
    discover_tables: DiscoverTables
    read_table: ReadTable
    collect_files: CollectFiles
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ..., resource_id: _Optional[str] = ..., deadline: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., run_now: _Optional[bool] = ..., hold_until: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., list_tally_companies: _Optional[_Union[ListTallyCompanies, _Mapping]] = ..., export_tally: _Optional[_Union[ExportTally, _Mapping]] = ..., discover_tables: _Optional[_Union[DiscoverTables, _Mapping]] = ..., read_table: _Optional[_Union[ReadTable, _Mapping]] = ..., collect_files: _Optional[_Union[CollectFiles, _Mapping]] = ...) -> None: ...

class ListTallyCompanies(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class ExportTally(_message.Message):
    __slots__ = ("company", "masters", "day_book", "months_per_export", "unless_unchanged")
    COMPANY_FIELD_NUMBER: _ClassVar[int]
    MASTERS_FIELD_NUMBER: _ClassVar[int]
    DAY_BOOK_FIELD_NUMBER: _ClassVar[int]
    MONTHS_PER_EXPORT_FIELD_NUMBER: _ClassVar[int]
    UNLESS_UNCHANGED_FIELD_NUMBER: _ClassVar[int]
    company: TallyCompanyRef
    masters: _containers.RepeatedScalarFieldContainer[TallyMaster]
    day_book: _containers.RepeatedCompositeFieldContainer[DateRange]
    months_per_export: int
    unless_unchanged: TallyAlterationIds
    def __init__(self, company: _Optional[_Union[TallyCompanyRef, _Mapping]] = ..., masters: _Optional[_Iterable[_Union[TallyMaster, str]]] = ..., day_book: _Optional[_Iterable[_Union[DateRange, _Mapping]]] = ..., months_per_export: _Optional[int] = ..., unless_unchanged: _Optional[_Union[TallyAlterationIds, _Mapping]] = ...) -> None: ...

class TallyCompanyRef(_message.Message):
    __slots__ = ("guid", "name")
    GUID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    guid: str
    name: str
    def __init__(self, guid: _Optional[str] = ..., name: _Optional[str] = ...) -> None: ...

class TallyAlterationIds(_message.Message):
    __slots__ = ("masters", "vouchers")
    MASTERS_FIELD_NUMBER: _ClassVar[int]
    VOUCHERS_FIELD_NUMBER: _ClassVar[int]
    masters: int
    vouchers: int
    def __init__(self, masters: _Optional[int] = ..., vouchers: _Optional[int] = ...) -> None: ...

class DateRange(_message.Message):
    __slots__ = ("first_day", "last_day")
    FIRST_DAY_FIELD_NUMBER: _ClassVar[int]
    LAST_DAY_FIELD_NUMBER: _ClassVar[int]
    first_day: str
    last_day: str
    def __init__(self, first_day: _Optional[str] = ..., last_day: _Optional[str] = ...) -> None: ...

class DiscoverTables(_message.Message):
    __slots__ = ("max_tables", "statement_timeout")
    MAX_TABLES_FIELD_NUMBER: _ClassVar[int]
    STATEMENT_TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    max_tables: int
    statement_timeout: _duration_pb2.Duration
    def __init__(self, max_tables: _Optional[int] = ..., statement_timeout: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ...) -> None: ...

class ReadTable(_message.Message):
    __slots__ = ("table", "key", "cursor", "since", "position", "limits")
    TABLE_FIELD_NUMBER: _ClassVar[int]
    KEY_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    SINCE_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    LIMITS_FIELD_NUMBER: _ClassVar[int]
    table: TableRef
    key: _containers.RepeatedScalarFieldContainer[str]
    cursor: str
    since: Value
    position: _containers.RepeatedCompositeFieldContainer[Value]
    limits: ReadLimits
    def __init__(self, table: _Optional[_Union[TableRef, _Mapping]] = ..., key: _Optional[_Iterable[str]] = ..., cursor: _Optional[str] = ..., since: _Optional[_Union[Value, _Mapping]] = ..., position: _Optional[_Iterable[_Union[Value, _Mapping]]] = ..., limits: _Optional[_Union[ReadLimits, _Mapping]] = ...) -> None: ...

class TableRef(_message.Message):
    __slots__ = ("namespace", "name")
    NAMESPACE_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    namespace: str
    name: str
    def __init__(self, namespace: _Optional[str] = ..., name: _Optional[str] = ...) -> None: ...

class ReadLimits(_message.Message):
    __slots__ = ("page_rows", "max_rows", "max_value_bytes", "statement_timeout", "lock_timeout")
    PAGE_ROWS_FIELD_NUMBER: _ClassVar[int]
    MAX_ROWS_FIELD_NUMBER: _ClassVar[int]
    MAX_VALUE_BYTES_FIELD_NUMBER: _ClassVar[int]
    STATEMENT_TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    LOCK_TIMEOUT_FIELD_NUMBER: _ClassVar[int]
    page_rows: int
    max_rows: int
    max_value_bytes: int
    statement_timeout: _duration_pb2.Duration
    lock_timeout: _duration_pb2.Duration
    def __init__(self, page_rows: _Optional[int] = ..., max_rows: _Optional[int] = ..., max_value_bytes: _Optional[int] = ..., statement_timeout: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ..., lock_timeout: _Optional[_Union[datetime.timedelta, _duration_pb2.Duration, _Mapping]] = ...) -> None: ...

class Value(_message.Message):
    __slots__ = ("text", "whole", "truth", "null")
    TEXT_FIELD_NUMBER: _ClassVar[int]
    WHOLE_FIELD_NUMBER: _ClassVar[int]
    TRUTH_FIELD_NUMBER: _ClassVar[int]
    NULL_FIELD_NUMBER: _ClassVar[int]
    text: str
    whole: int
    truth: bool
    null: bool
    def __init__(self, text: _Optional[str] = ..., whole: _Optional[int] = ..., truth: _Optional[bool] = ..., null: _Optional[bool] = ...) -> None: ...

class CollectFiles(_message.Message):
    __slots__ = ("max_files", "max_file_bytes", "resend", "last_kept_job_id", "max_bytes")
    MAX_FILES_FIELD_NUMBER: _ClassVar[int]
    MAX_FILE_BYTES_FIELD_NUMBER: _ClassVar[int]
    RESEND_FIELD_NUMBER: _ClassVar[int]
    LAST_KEPT_JOB_ID_FIELD_NUMBER: _ClassVar[int]
    MAX_BYTES_FIELD_NUMBER: _ClassVar[int]
    max_files: int
    max_file_bytes: int
    resend: bool
    last_kept_job_id: str
    max_bytes: int
    def __init__(self, max_files: _Optional[int] = ..., max_file_bytes: _Optional[int] = ..., resend: _Optional[bool] = ..., last_kept_job_id: _Optional[str] = ..., max_bytes: _Optional[int] = ...) -> None: ...

class JobAccepted(_message.Message):
    __slots__ = ("job_id", "attempt")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ...) -> None: ...

class CancelJob(_message.Message):
    __slots__ = ("job_id", "attempt")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ...) -> None: ...

class Chunk(_message.Message):
    __slots__ = ("job_id", "attempt", "index", "compression", "data", "sha256")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    INDEX_FIELD_NUMBER: _ClassVar[int]
    COMPRESSION_FIELD_NUMBER: _ClassVar[int]
    DATA_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    index: int
    compression: Compression
    data: bytes
    sha256: bytes
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ..., index: _Optional[int] = ..., compression: _Optional[_Union[Compression, str]] = ..., data: _Optional[bytes] = ..., sha256: _Optional[bytes] = ...) -> None: ...

class ChunkAck(_message.Message):
    __slots__ = ("job_id", "attempt", "next_index")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    NEXT_INDEX_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    next_index: int
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ..., next_index: _Optional[int] = ...) -> None: ...

class JobFinished(_message.Message):
    __slots__ = ("job_id", "attempt", "outcome", "reason", "chunk_count", "parts", "tally_companies", "tally_exported", "table_read", "files_collected")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    OUTCOME_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    CHUNK_COUNT_FIELD_NUMBER: _ClassVar[int]
    PARTS_FIELD_NUMBER: _ClassVar[int]
    TALLY_COMPANIES_FIELD_NUMBER: _ClassVar[int]
    TALLY_EXPORTED_FIELD_NUMBER: _ClassVar[int]
    TABLE_READ_FIELD_NUMBER: _ClassVar[int]
    FILES_COLLECTED_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    outcome: JobOutcome
    reason: JobReason
    chunk_count: int
    parts: _containers.RepeatedCompositeFieldContainer[Part]
    tally_companies: TallyCompanies
    tally_exported: TallyExported
    table_read: TableRead
    files_collected: FilesCollected
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ..., outcome: _Optional[_Union[JobOutcome, str]] = ..., reason: _Optional[_Union[JobReason, str]] = ..., chunk_count: _Optional[int] = ..., parts: _Optional[_Iterable[_Union[Part, _Mapping]]] = ..., tally_companies: _Optional[_Union[TallyCompanies, _Mapping]] = ..., tally_exported: _Optional[_Union[TallyExported, _Mapping]] = ..., table_read: _Optional[_Union[TableRead, _Mapping]] = ..., files_collected: _Optional[_Union[FilesCollected, _Mapping]] = ...) -> None: ...

class JobClosed(_message.Message):
    __slots__ = ("job_id", "attempt")
    JOB_ID_FIELD_NUMBER: _ClassVar[int]
    ATTEMPT_FIELD_NUMBER: _ClassVar[int]
    job_id: str
    attempt: int
    def __init__(self, job_id: _Optional[str] = ..., attempt: _Optional[int] = ...) -> None: ...

class Part(_message.Message):
    __slots__ = ("first_chunk", "chunk_count", "size_bytes", "sha256", "tally_export", "catalog", "rows", "file")
    FIRST_CHUNK_FIELD_NUMBER: _ClassVar[int]
    CHUNK_COUNT_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    TALLY_EXPORT_FIELD_NUMBER: _ClassVar[int]
    CATALOG_FIELD_NUMBER: _ClassVar[int]
    ROWS_FIELD_NUMBER: _ClassVar[int]
    FILE_FIELD_NUMBER: _ClassVar[int]
    first_chunk: int
    chunk_count: int
    size_bytes: int
    sha256: bytes
    tally_export: TallyExportPart
    catalog: CatalogPart
    rows: RowsPart
    file: FilePart
    def __init__(self, first_chunk: _Optional[int] = ..., chunk_count: _Optional[int] = ..., size_bytes: _Optional[int] = ..., sha256: _Optional[bytes] = ..., tally_export: _Optional[_Union[TallyExportPart, _Mapping]] = ..., catalog: _Optional[_Union[CatalogPart, _Mapping]] = ..., rows: _Optional[_Union[RowsPart, _Mapping]] = ..., file: _Optional[_Union[FilePart, _Mapping]] = ...) -> None: ...

class TallyExportPart(_message.Message):
    __slots__ = ("masters", "day_book")
    MASTERS_FIELD_NUMBER: _ClassVar[int]
    DAY_BOOK_FIELD_NUMBER: _ClassVar[int]
    masters: TallyMaster
    day_book: DateRange
    def __init__(self, masters: _Optional[_Union[TallyMaster, str]] = ..., day_book: _Optional[_Union[DateRange, _Mapping]] = ...) -> None: ...

class CatalogPart(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class RowsPart(_message.Message):
    __slots__ = ("rows",)
    ROWS_FIELD_NUMBER: _ClassVar[int]
    rows: int
    def __init__(self, rows: _Optional[int] = ...) -> None: ...

class FilePart(_message.Message):
    __slots__ = ("name", "modified_at")
    NAME_FIELD_NUMBER: _ClassVar[int]
    MODIFIED_AT_FIELD_NUMBER: _ClassVar[int]
    name: str
    modified_at: _timestamp_pb2.Timestamp
    def __init__(self, name: _Optional[str] = ..., modified_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class TallyCompanies(_message.Message):
    __slots__ = ("companies",)
    COMPANIES_FIELD_NUMBER: _ClassVar[int]
    companies: _containers.RepeatedCompositeFieldContainer[TallyCompany]
    def __init__(self, companies: _Optional[_Iterable[_Union[TallyCompany, _Mapping]]] = ...) -> None: ...

class TallyCompany(_message.Message):
    __slots__ = ("company", "books_from", "alteration_ids")
    COMPANY_FIELD_NUMBER: _ClassVar[int]
    BOOKS_FROM_FIELD_NUMBER: _ClassVar[int]
    ALTERATION_IDS_FIELD_NUMBER: _ClassVar[int]
    company: TallyCompanyRef
    books_from: str
    alteration_ids: TallyAlterationIds
    def __init__(self, company: _Optional[_Union[TallyCompanyRef, _Mapping]] = ..., books_from: _Optional[str] = ..., alteration_ids: _Optional[_Union[TallyAlterationIds, _Mapping]] = ...) -> None: ...

class TallyExported(_message.Message):
    __slots__ = ("alteration_ids",)
    ALTERATION_IDS_FIELD_NUMBER: _ClassVar[int]
    alteration_ids: TallyAlterationIds
    def __init__(self, alteration_ids: _Optional[_Union[TallyAlterationIds, _Mapping]] = ...) -> None: ...

class TableRead(_message.Message):
    __slots__ = ("rows", "complete", "position", "high_water", "values_too_large")
    ROWS_FIELD_NUMBER: _ClassVar[int]
    COMPLETE_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    HIGH_WATER_FIELD_NUMBER: _ClassVar[int]
    VALUES_TOO_LARGE_FIELD_NUMBER: _ClassVar[int]
    rows: int
    complete: bool
    position: _containers.RepeatedCompositeFieldContainer[Value]
    high_water: Value
    values_too_large: int
    def __init__(self, rows: _Optional[int] = ..., complete: _Optional[bool] = ..., position: _Optional[_Iterable[_Union[Value, _Mapping]]] = ..., high_water: _Optional[_Union[Value, _Mapping]] = ..., values_too_large: _Optional[int] = ...) -> None: ...

class FilesCollected(_message.Message):
    __slots__ = ("sent", "seen_before", "still_changing", "too_large")
    SENT_FIELD_NUMBER: _ClassVar[int]
    SEEN_BEFORE_FIELD_NUMBER: _ClassVar[int]
    STILL_CHANGING_FIELD_NUMBER: _ClassVar[int]
    TOO_LARGE_FIELD_NUMBER: _ClassVar[int]
    sent: int
    seen_before: int
    still_changing: int
    too_large: int
    def __init__(self, sent: _Optional[int] = ..., seen_before: _Optional[int] = ..., still_changing: _Optional[int] = ..., too_large: _Optional[int] = ...) -> None: ...

class TableCatalog(_message.Message):
    __slots__ = ("tables", "left_out")
    TABLES_FIELD_NUMBER: _ClassVar[int]
    LEFT_OUT_FIELD_NUMBER: _ClassVar[int]
    tables: _containers.RepeatedCompositeFieldContainer[FoundTable]
    left_out: int
    def __init__(self, tables: _Optional[_Iterable[_Union[FoundTable, _Mapping]]] = ..., left_out: _Optional[int] = ...) -> None: ...

class FoundTable(_message.Message):
    __slots__ = ("table", "is_view", "columns", "primary_key", "foreign_keys", "estimated_rows")
    TABLE_FIELD_NUMBER: _ClassVar[int]
    IS_VIEW_FIELD_NUMBER: _ClassVar[int]
    COLUMNS_FIELD_NUMBER: _ClassVar[int]
    PRIMARY_KEY_FIELD_NUMBER: _ClassVar[int]
    FOREIGN_KEYS_FIELD_NUMBER: _ClassVar[int]
    ESTIMATED_ROWS_FIELD_NUMBER: _ClassVar[int]
    table: TableRef
    is_view: bool
    columns: _containers.RepeatedCompositeFieldContainer[FoundColumn]
    primary_key: _containers.RepeatedScalarFieldContainer[str]
    foreign_keys: _containers.RepeatedCompositeFieldContainer[FoundForeignKey]
    estimated_rows: int
    def __init__(self, table: _Optional[_Union[TableRef, _Mapping]] = ..., is_view: _Optional[bool] = ..., columns: _Optional[_Iterable[_Union[FoundColumn, _Mapping]]] = ..., primary_key: _Optional[_Iterable[str]] = ..., foreign_keys: _Optional[_Iterable[_Union[FoundForeignKey, _Mapping]]] = ..., estimated_rows: _Optional[int] = ...) -> None: ...

class FoundColumn(_message.Message):
    __slots__ = ("name", "declared_type", "nullable", "cursor", "indexed", "moved")
    NAME_FIELD_NUMBER: _ClassVar[int]
    DECLARED_TYPE_FIELD_NUMBER: _ClassVar[int]
    NULLABLE_FIELD_NUMBER: _ClassVar[int]
    CURSOR_FIELD_NUMBER: _ClassVar[int]
    INDEXED_FIELD_NUMBER: _ClassVar[int]
    MOVED_FIELD_NUMBER: _ClassVar[int]
    name: str
    declared_type: str
    nullable: bool
    cursor: CursorKind
    indexed: bool
    moved: bool
    def __init__(self, name: _Optional[str] = ..., declared_type: _Optional[str] = ..., nullable: _Optional[bool] = ..., cursor: _Optional[_Union[CursorKind, str]] = ..., indexed: _Optional[bool] = ..., moved: _Optional[bool] = ...) -> None: ...

class FoundForeignKey(_message.Message):
    __slots__ = ("columns", "referred_table", "referred_columns")
    COLUMNS_FIELD_NUMBER: _ClassVar[int]
    REFERRED_TABLE_FIELD_NUMBER: _ClassVar[int]
    REFERRED_COLUMNS_FIELD_NUMBER: _ClassVar[int]
    columns: _containers.RepeatedScalarFieldContainer[str]
    referred_table: TableRef
    referred_columns: _containers.RepeatedScalarFieldContainer[str]
    def __init__(self, columns: _Optional[_Iterable[str]] = ..., referred_table: _Optional[_Union[TableRef, _Mapping]] = ..., referred_columns: _Optional[_Iterable[str]] = ...) -> None: ...

class UpdateOffer(_message.Message):
    __slots__ = ("manifest", "signature", "key_id")
    MANIFEST_FIELD_NUMBER: _ClassVar[int]
    SIGNATURE_FIELD_NUMBER: _ClassVar[int]
    KEY_ID_FIELD_NUMBER: _ClassVar[int]
    manifest: bytes
    signature: bytes
    key_id: str
    def __init__(self, manifest: _Optional[bytes] = ..., signature: _Optional[bytes] = ..., key_id: _Optional[str] = ...) -> None: ...

class ReleaseManifest(_message.Message):
    __slots__ = ("version", "replaces_from", "released_at", "files", "installers")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    REPLACES_FROM_FIELD_NUMBER: _ClassVar[int]
    RELEASED_AT_FIELD_NUMBER: _ClassVar[int]
    FILES_FIELD_NUMBER: _ClassVar[int]
    INSTALLERS_FIELD_NUMBER: _ClassVar[int]
    version: str
    replaces_from: str
    released_at: _timestamp_pb2.Timestamp
    files: _containers.RepeatedCompositeFieldContainer[ReleaseFile]
    installers: _containers.RepeatedCompositeFieldContainer[ReleaseInstaller]
    def __init__(self, version: _Optional[str] = ..., replaces_from: _Optional[str] = ..., released_at: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., files: _Optional[_Iterable[_Union[ReleaseFile, _Mapping]]] = ..., installers: _Optional[_Iterable[_Union[ReleaseInstaller, _Mapping]]] = ...) -> None: ...

class ReleaseInstaller(_message.Message):
    __slots__ = ("os", "architecture", "name", "sha256", "size_bytes")
    OS_FIELD_NUMBER: _ClassVar[int]
    ARCHITECTURE_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    os: OperatingSystem
    architecture: Architecture
    name: str
    sha256: bytes
    size_bytes: int
    def __init__(self, os: _Optional[_Union[OperatingSystem, str]] = ..., architecture: _Optional[_Union[Architecture, str]] = ..., name: _Optional[str] = ..., sha256: _Optional[bytes] = ..., size_bytes: _Optional[int] = ...) -> None: ...

class ReleaseFile(_message.Message):
    __slots__ = ("os", "architecture", "sha256", "size_bytes")
    OS_FIELD_NUMBER: _ClassVar[int]
    ARCHITECTURE_FIELD_NUMBER: _ClassVar[int]
    SHA256_FIELD_NUMBER: _ClassVar[int]
    SIZE_BYTES_FIELD_NUMBER: _ClassVar[int]
    os: OperatingSystem
    architecture: Architecture
    sha256: bytes
    size_bytes: int
    def __init__(self, os: _Optional[_Union[OperatingSystem, str]] = ..., architecture: _Optional[_Union[Architecture, str]] = ..., sha256: _Optional[bytes] = ..., size_bytes: _Optional[int] = ...) -> None: ...

class WithdrawUpdate(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class UpdateStatus(_message.Message):
    __slots__ = ("version", "phase")
    VERSION_FIELD_NUMBER: _ClassVar[int]
    PHASE_FIELD_NUMBER: _ClassVar[int]
    version: str
    phase: UpdatePhase
    def __init__(self, version: _Optional[str] = ..., phase: _Optional[_Union[UpdatePhase, str]] = ...) -> None: ...
