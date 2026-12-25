/**
 * Typed clients for control-api and data-api, generated from their OpenAPI specs (`make codegen`).
 * Server-side only in the apps: access tokens never reach browser JavaScript (see apps/web/lib/api.ts).
 */
import createClient, { type Middleware } from "openapi-fetch";

import type { components as ControlComponents, paths as ControlPaths } from "./generated/control";
import type { components as DataComponents, paths as DataPaths } from "./generated/data";

export type { ControlPaths, DataPaths };
export type Schemas = ControlComponents["schemas"];
export type Me = Schemas["MeOut"];
export type Membership = Schemas["MembershipSummary"];
export type Org = Schemas["OrgOut"];
export type Team = Schemas["TeamOut"];
export type Member = Schemas["MemberOut"];
export type Invite = Schemas["InviteOut"];
export type AuditEvent = Schemas["AuditEventOut"];
export type NotificationItem = Schemas["NotificationOut"];
export type TenantRow = Schemas["TenantRow"];
export type TenantDetail = Schemas["TenantDetail"];
export type StaffSource = Schemas["StaffSourceOut"];
export type StaffRun = Schemas["StaffRunOut"];
export type CustomerRole = Membership["role"];
export type Upload = Schemas["UploadOut"];
export type UploadTicket = Schemas["UploadTicketOut"];
export type UploadPage = Schemas["Page_UploadOut_"];
export type InboundAddress = Schemas["InboundAddressOut"];
export type SftpAccess = Schemas["SftpAccessOut"];
export type SftpKey = Schemas["SftpKeyOut"];
export type BridgeAgent = Schemas["BridgeAgentOut"];
export type BridgeResource = Schemas["BridgeResourceOut"];
export type BridgePairingCode = Schemas["BridgePairingCodeOut"];
export type BridgeInstallers = Schemas["BridgeInstallersOut"];
export type BridgeInstaller = Schemas["BridgeInstallerOut"];
export type TallyCompany = Schemas["TallyCompanyOut"];
export type TallyCompanies = Schemas["TallyCompaniesOut"];
/** What DCS reads on a paired computer (S-07, S-08; P5-T8b, ADR-0164). */
export type BridgeSource = Schemas["BridgeSourceOut"];
export type BridgeSourceIn = Schemas["BridgeSourceIn"];
export type BridgeSettingsIn = Schemas["BridgeSettingsIn"];
export type BusinessProfile = Schemas["BusinessProfile"];
export type BusinessProfileOptions = Schemas["BusinessProfileOptionsOut"];
export type ProfileOption = Schemas["ProfileOption"];
export type Consent = Schemas["ConsentOut"];
export type ConsentRecord = Schemas["ConsentRecordOut"];
export type LlmMode = Consent["llm_mode"];
export type Source = Schemas["SourceOut"];
export type SourceRun = Schemas["RunOut"];
export type SourceRunDetail = Schemas["RunDetailOut"];
export type SourceRunPage = Schemas["Page_RunOut_"];
export type SourcePatch = Schemas["SourcePatch"];
/** API sources (S-03, S-08, S-09; P4-T5a, P4-T9a). */
export type ApiSourceIn = Schemas["ApiSourceIn"];
export type ApiSource = Schemas["ApiSourceOut"];
/** Database sources (S-04, S-08; P5-T2a, P5-T8a, ADR-0154). */
export type DatabaseSourceIn = Schemas["DatabaseSourceIn"];
export type DatabaseSource = Schemas["DatabaseSourceOut"];
/** What its server is trusted by (ADR-0166), and the SSH server it is reached through (ADR-0175). */
export type DatabaseTls = Schemas["DatabaseTlsOut"];
export type DatabaseTlsIn = Schemas["DatabaseTlsIn"];
export type Certificate = Schemas["CertificateOut"];
export type ServerCertificate = Schemas["ServerCertificateOut"];
export type DatabaseSsh = Schemas["DatabaseSshOut"];
export type DatabaseSshIn = Schemas["DatabaseSshIn"];
export type SshHostKey = Schemas["SshHostKeyOut"];
export type ShownHostKey = Schemas["ShownHostKeyOut"];
export type SourceTables = Schemas["SourceTablesOut"];
export type SourceTable = Schemas["SourceTableOut"];
export type SourceTableDetail = Schemas["SourceTableDetailOut"];
export type SourceColumn = Schemas["SourceColumnOut"];
export type TableChoice = Schemas["TableChoiceOut"];
/** An API source's schedule and freshness (S-01, S-08; P4-T6a, ADR-0125). */
export type SourceSchedule = Schemas["SourceScheduleOut"];
export type SourceScheduleIn = Schemas["SourceScheduleIn"];
export type SourceFreshness = Schemas["SourceFreshnessOut"];
/** An API source's webhooks (S-08; P4-T6c, ADR-0127). */
export type ApiWebhook = Schemas["ApiWebhookOut"];
export type WebhookSecret = Schemas["WebhookSecretOut"];
export type ConnectorWebhooks = Schemas["ConnectorWebhooksOut"];
export type CatalogEntrySummary = Schemas["CatalogEntrySummaryOut"];
export type DrivePick = Schemas["DrivePick"];
export type DriveEntry = Schemas["DriveEntryOut"];
export type DriveListing = Schemas["DriveListingOut"];
export type DrivePicker = Schemas["PickerOut"];
export type CatalogEntry = Schemas["CatalogEntryOut"];
export type AcquisitionPlan = Schemas["AcquisitionPlanOut"];
export type AcquisitionPlanItem = Schemas["PlanItemOut"];
export type PlanTool = Schemas["PlanToolIn"];
export type Connector = Schemas["ConnectorOut"];
export type ConnectorAuth = Schemas["ConnectorAuthOut"];
export type ConnectorAuthField = Schemas["ConnectorAuthFieldOut"];
export type ConnectorStream = Schemas["ConnectorStreamOut"];
export type SourceCheck = Schemas["SourceCheckOut"];
export type SourceDiscover = Schemas["SourceDiscoverOut"];
export type DiscoveredStream = Schemas["DiscoveredStreamOut"];
export type SourceRunStream = Schemas["RunStreamOut"];
export type SourceRunBridge = Schemas["RunBridgeOut"];
/** An OAuth sign-in at the vendor, started (P4-T5b, ADR-0122). */
export type OAuthStart = Schemas["OAuthStartOut"];

/** data-api schemas (raw registry datasets, P1-T11b). */
export type DataSchemas = DataComponents["schemas"];
export type DatasetSummary = DataSchemas["DatasetSummary"];
export type DatasetList = DataSchemas["DatasetList"];
export type DatasetDetail = DataSchemas["DatasetDetail"];
export type DatasetColumn = DataSchemas["ColumnInfo"];
export type DatasetRowPage = DataSchemas["RowPage"];
export type DatasetRow = DataSchemas["Row"];
export type DatasetProfile = DataSchemas["DatasetProfileOut"];
export type DocumentSummary = DataSchemas["DocumentSummary"];
export type DocumentList = DataSchemas["DocumentList"];
export type DocumentDetail = DataSchemas["DocumentDetail"];
export type DocumentTable = DataSchemas["DocumentTable"];
export type DocumentChunk = DataSchemas["Chunk"];
export type DocumentChunkPage = DataSchemas["ChunkPage"];
export type DocumentSearchHit = DataSchemas["SearchHit"];
export type DocumentSearchResult = DataSchemas["SearchResult"];
export type ColumnProfile = DataSchemas["ColumnProfileOut"];
export type CandidateKey = DataSchemas["CandidateKey"];
export type TemporalSummary = DataSchemas["TemporalSummary"];
export type DatasetLink = DataSchemas["DatasetLink"];
/** The business model in core (Model explorer, P2-T13a). */
export type CoreColumn = DataSchemas["CoreColumn"];
export type CoreEntityInfo = DataSchemas["CoreEntityInfo"];
export type CoreEntity = DataSchemas["CoreEntity"];
export type CoreEntityList = DataSchemas["CoreEntityList"];
export type CoreRecordSummary = DataSchemas["CoreRecordSummary"];
export type CoreRecordPage = DataSchemas["CoreRecordPage"];
export type CoreRecord = DataSchemas["CoreRecord"];
export type CoreSourceRef = DataSchemas["SourceRef"];
export type CoreVersion = DataSchemas["CoreVersion"];
/** The Mapping Workbench (D-03; P2-T13b, ADR-0071 to ADR-0074). */
export type MappingVersionSummary = DataSchemas["VersionSummary"];
export type MappingVersionList = DataSchemas["VersionList"];
export type MappingVersion = DataSchemas["Version"];
export type MappingWorkbench = DataSchemas["Workbench"];
export type WorkbenchColumn = DataSchemas["DatasetColumn"];
export type DslValidateIn = DataSchemas["ValidateIn"];
export type DslValidateOut = DataSchemas["ValidateOut"];
export type DslCompletion = DataSchemas["CompletionOut"];
export type DryRunPreview = DataSchemas["Preview"];
export type DryRunPreviewRow = DataSchemas["PreviewRow"];
export type TpsSummary = DataSchemas["TpsSummary"];
export type TpsList = DataSchemas["TpsList"];
export type MappingEditOut = Schemas["EditOut"];
export type MappingTrialOut = Schemas["TrialOut"];
export type MappingDecisionOut = Schemas["DecisionOut"];
export type ReplayOut = Schemas["ReplayOut"];
/** The review queue (D-04, ADR-0063) and the Data Readiness Profile (D-09, ADR-0070). */
export type ReviewItem = DataSchemas["ReviewItem"];
export type ReviewList = DataSchemas["ReviewList"];
export type DrpSnapshot = DataSchemas["DrpSnapshot"];
/** A request to the DCS team about a dataset's mapping (a concierge case, ADR-0078). */
export type ConciergeCase = Schemas["CaseOut"];
export type ConciergeHelp = Schemas["HelpOut"];
/** Tool runs and their results (T-05, ADR-0089): starting one is control-api's, reading them data-api's. */
export type ToolRunStarted = Schemas["ToolRunOut"];
export type ToolRunSummary = DataSchemas["ToolRunSummary"];
export type ToolRunList = DataSchemas["ToolRunList"];
export type ToolRunDetail = DataSchemas["ToolRunDetail"];
export type RunInsight = DataSchemas["RunInsight"];
export type RunArtifact = DataSchemas["RunArtifact"];
export type RunActionProposal = DataSchemas["RunActionProposal"];
/** Decisions about an action proposal (ADR-0106): made through control-api, stored and never executed. */
export type ProposalDecision = DataSchemas["ProposalDecision"];
export type ProposalDecisionIn = Schemas["ProposalDecisionIn"];
export type ProposalDecisionOut = Schemas["ProposalDecisionOut"];
/** T-06's feed (ADR-0107): insights across tools with their pins, open proposals; pinning is control-api's. */
export type FeedInsight = DataSchemas["FeedInsight"];
export type InsightFeed = DataSchemas["InsightFeed"];
export type InsightPin = DataSchemas["InsightPin"];
export type InsightTools = DataSchemas["InsightTools"];
export type ProposalItem = DataSchemas["ProposalItem"];
export type ProposalList = DataSchemas["ProposalList"];
export type InsightPinOut = Schemas["InsightPinOut"];
/** A run's latest attempt's log lines, for people who manage tools (ADR-0102): the tool's own words, shown as text. */
export type RunLogs = DataSchemas["RunLogs"];

/** The toolkit recommendation (T-01, ADR-0092): asking for an assessment, and the latest version with its changes. */
export type AssessmentRequested = Schemas["AssessmentRequested"];
export type Recommendation = Schemas["Recommendation"];
export type RecommendationItem = Schemas["RecommendationItem"];
export type RecommendationChange = Schemas["RecommendationChange"];
export type RecommendationGap = Schemas["RecommendationGap"];
export type RecommendationSettings = Schemas["RecommendationSettings"];
export type RecommendationUnlockHint = Schemas["UnlockHintOut"];
export type RecommendationFactor = Schemas["FactorOut"];
export type RecommendationExplanation = Schemas["ExplanationOut"];
export type RecommendationRequirement = Schemas["RequirementOut"];

/** The toolkit (T-04, ADR-0093): activating a recommended tool, and the activated tools with the plan's primary places. */
export type ActivateTool = Schemas["ActivateIn"];
export type ToolActivation = Schemas["ActivationOut"];
export type ToolActivationList = Schemas["ActivationList"];
/** A change to a tool in the toolkit: its status, its schedule or both (ADR-0098, ADR-0103). */
export type ToolActivationChange = Schemas["ActivationChange"];
/** A tool's scheduled runs as the toolkit says them, and as T-04 sets them (ADR-0103). */
export type ToolSchedule = Schemas["ScheduleOut"];
export type ToolScheduleChange = Schemas["ScheduleIn"];

/** The marketplace (T-02, T-03, ADR-0096): the tools offered, at the version assessed, with their requirements in words. */
export type OfferedTool = Schemas["OfferedTool"];
export type OfferedToolList = Schemas["OfferedToolList"];
export type OfferedToolDetail = Schemas["OfferedToolDetail"];
export type ToolCategoryCount = Schemas["CategoryCount"];
export type ToolPrice = Schemas["AddonPrice"];
export type ToolRequirementText = Schemas["RequirementText"];

/** RFC 9457 problem details as returned by every DCS API. */
export interface Problem {
  type: string;
  title: string;
  status: number;
  detail?: string;
  instance?: string;
  permission?: string;
  step_up_acr?: string;
  /** Where the request is wrong: FastAPI's objects, or a route's own sentences ("/settings/host: what is wrong"). */
  errors?: ({ loc: (string | number)[]; msg: string; type: string } | string)[];
}

export interface ClientOptions {
  baseUrl: string;
  accessToken?: string;
  orgId?: string;
  fetch?: typeof fetch;
}

function authMiddleware(opts: ClientOptions): Middleware {
  return {
    onRequest({ request }) {
      if (opts.accessToken) request.headers.set("Authorization", `Bearer ${opts.accessToken}`);
      if (opts.orgId) request.headers.set("X-DCS-Org", opts.orgId);
      return request;
    },
  };
}

export function createControlClient(opts: ClientOptions) {
  const client = createClient<ControlPaths>({ baseUrl: opts.baseUrl, fetch: opts.fetch });
  client.use(authMiddleware(opts));
  return client;
}

export function createDataClient(opts: ClientOptions) {
  const client = createClient<DataPaths>({ baseUrl: opts.baseUrl, fetch: opts.fetch });
  client.use(authMiddleware(opts));
  return client;
}

/** Slug of a problem type, e.g. "mfa-required" from "https://errors.dcs-pis.app/mfa-required". */
export function problemSlug(problem: Pick<Problem, "type"> | undefined | null): string | undefined {
  if (!problem?.type) return undefined;
  const parts = problem.type.split("/");
  return parts[parts.length - 1] || undefined;
}

export function isProblem(value: unknown): value is Problem {
  return (
    typeof value === "object" &&
    value !== null &&
    typeof (value as Problem).type === "string" &&
    typeof (value as Problem).status === "number"
  );
}

export { type ApiResult, outcomeOf, type PageOutcome, problemMessage, toProblem } from "./result";
