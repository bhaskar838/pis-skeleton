import type { BridgeAgent, BridgeSource, Connector, DatasetList, Source, SourceDiscover, SourceRunPage, SourceTables } from "@dcs/api-client";
import {
  Badge,
  Button,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  EmptyState,
  ForbiddenState,
  formatDateTime,
  formatNumber,
  Notice,
  PageHeader,
  relativeTime,
  Table,
  TBody,
  TD,
  TH,
  THead,
  TR,
  cn,
} from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { LiveRefresh } from "@/components/shell/live";
import {
  ConnectionSettings,
  ScheduleSettings,
  WebhookSettings,
  SignInControl,
  StreamSettings,
  SyncControls,
} from "@/components/sources/api-source-controls";
import { BridgeSettings } from "@/components/sources/bridge-settings";
import { DatabaseConnection } from "@/components/sources/database-connection";
import { DatabaseTables } from "@/components/sources/database-tables";
import { DriveFiles } from "@/components/sources/drive-files";
import { SourceSettings } from "@/components/sources/source-settings";
import { call } from "@/lib/api";
import { adapterLabel, fromDayText, isDatabase, isFolder, machineState, placesOf } from "@/lib/bridge";
import { authLabel, connectorLabel, needsSignIn, oauthAuth, providerLabel, signinNotice } from "@/lib/connectors";
import { requireContext } from "@/lib/context";
import { trustText, unconfirmed } from "@/lib/databases";
import { DRIVE_CONNECTORS, driveLabel, picksOf } from "@/lib/drives";
import { parserLabel } from "@/lib/ingest";
import { can } from "@/lib/org";
import {
  chosenTables,
  freshnessView,
  isSynced,
  readsFile,
  runReason,
  runStatus,
  scheduleText,
  sourceChannel,
  sourceStatus,
  triggerLabel,
} from "@/lib/sources";

import {
  browseDrive,
  checkSource,
  createWebhookSecret,
  drivePicker,
  foundTables,
  lookIntoDatabase,
  makeKeyPair,
  saveDriveFiles,
  serverCertificate,
  sshHostKey,
  startSignIn,
  syncSource,
  tableColumns,
  updateBridgeSettings,
  updateConnection,
  updateSchedule,
  updateSource,
} from "../actions";

export const metadata: Metadata = { title: "Source" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const TABS = [
  { id: "overview", label: "Overview" },
  { id: "streams", label: "Streams" },
  { id: "schedule", label: "Schedule" },
  { id: "tables", label: "Tables" },
  { id: "history", label: "Sync history" },
  { id: "settings", label: "Settings" },
] as const;
type Tab = (typeof TABS)[number]["id"];

/** A file source has no streams and no schedule: its tables are what each file gave, when it arrived. A drive source's
 * one stream is the files picked, so its Streams tab is called Files (ADR-0148). A database's streams are its tables,
 * so that tab is called Tables, and what they became in DCS, Datasets (ADR-0156); so are those of a database a paired
 * computer reads (ADR-0178). Any other source on one reads one thing, a Tally company or a folder, so it has none
 * (ADR-0164). */
function tabsFor(source: Source) {
  const { channel } = source;
  const database = chosenTables(source) !== undefined;
  const drive = DRIVE_CONNECTORS.has(source.api?.connector ?? "");
  const renamed: Record<string, string> = database ? { streams: "Tables", tables: "Datasets" } : drive ? { streams: "Files" } : {};
  const has = (id: Tab) =>
    id === "streams" ? isSynced(channel) && (channel !== "bridge" || database) : id !== "schedule" || isSynced(channel);
  return TABS.filter((t) => has(t.id)).map((t) => ({
    ...t,
    label: renamed[t.id] ?? t.label,
  }));
}

interface Props {
  params: Promise<{ sourceId: string }>;
  searchParams: Promise<{ tab?: string; cursor?: string; signin?: string; reason?: string }>;
}

// S-08 (ADR-0039): overview, the tables it brought in, its runs and its settings. Files arrive when they are sent, so a
// file source has no schedule tab; schema drift arrives with Phase 7. An API source (P4-T9a, ADR-0118) adds its
// connector, sign-in and sync now to the overview, a Streams tab, and its settings and credential; a Schedule tab and
// its freshness (P4-T6a, ADR-0125). An OAuth source (P4-T5b2, ADR-0122) signs in at its provider's page; `/oauth/callback` returns
// here with `signin` (and `reason`), which only ever pick fixed words. A database source (P5-T8a, ADR-0156) is the same
// with tables for streams; its Settings are where it is, the SSH server on the way and what its certificate is trusted by
// (P5-T8c, ADR-0176). One on a paired computer (P5-T8b, ADR-0164) says how that computer stands, and its settings are
// where the company is read and from which day; a database there (P5-T5b, ADR-0178) has a Tables tab too, filled by asking
// that computer.
export default async function SourcePage({ params, searchParams }: Props) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const { sourceId } = await params;
  if (!UUID.test(sourceId)) notFound();
  const sp = await searchParams;
  const result = await call<Source>(`/v1/sources/${sourceId}`, { org: membership.org_id });
  if (!result.ok) return <ApiState result={result} returnTo={`/sources/${sourceId}`} />;
  const source = result.data;
  const tabs = tabsFor(source);
  const tab: Tab = tabs.find((t) => t.id === sp.tab)?.id ?? "overview";
  const canWrite = can(membership, "sources:write");
  const st = sourceStatus(source.status);
  const base = `/sources/${source.id}`;
  const signin = signinNotice(sp.signin, sp.reason);

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/sources" className="text-muted-foreground hover:underline">
          Data sources
        </Link>
      </nav>
      <PageHeader
        title={source.name}
        description={`${sourceChannel(source.channel).label} · added ${formatDateTime(source.created_at)}`}
        actions={<Badge tone={st.tone}>{st.label}</Badge>}
      />
      {signin ? (
        <div className="mb-4">
          <Notice tone={signin.tone}>
            <p className="font-medium">{signin.title}</p>
            <p className="mt-1">{signin.help}</p>
          </Notice>
        </div>
      ) : null}
      <LiveRefresh orgId={membership.org_id} events={["sync.status", "source.status", "bridge.agent", "ingestion.batch.committed"]} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      <nav aria-label="Source sections" className="mb-6 flex gap-1 border-b border-border text-sm">
        {tabs.map((t) => (
          <Link
            key={t.id}
            href={t.id === "overview" ? base : `${base}?tab=${t.id}`}
            aria-current={tab === t.id ? "page" : undefined}
            className={cn(
              "-mb-px border-b-2 border-transparent px-3 py-2 text-muted-foreground hover:text-foreground",
              tab === t.id && "border-primary font-medium text-foreground",
            )}
          >
            {t.label}
          </Link>
        ))}
      </nav>
      {tab !== "streams" && chosenTables(source)?.length === 0 && canWrite ? (
        <div className="mb-4">
          <Notice tone="warning">
            DCS reads only the tables you choose from this database, and none are chosen yet.{" "}
            <Link href={`${base}?tab=streams`} className="underline underline-offset-4">
              Choose tables
            </Link>
          </Notice>
        </div>
      ) : null}
      {tab !== "settings" && source.database && (source.status === "error" || unconfirmed(source.database)) ? (
        <div className="mb-4">
          <Notice tone={source.status === "error" ? "danger" : "warning"}>
            {source.status === "error"
              ? "Your SSH server showed another host key than the one you confirmed, so DCS stopped syncing. If you replaced the server, confirm its new key; if nobody did, someone else may be answering in its place."
              : "DCS signs in through your SSH server once you have confirmed that it is yours."}{" "}
            <Link href={`${base}?tab=settings`} className="underline underline-offset-4">
              Look at its host key
            </Link>
          </Notice>
        </div>
      ) : null}
      {tab !== "streams" && source.api?.files && source.api.files.length === 0 && canWrite ? (
        <div className="mb-4">
          <Notice tone="warning">
            DCS reads only the files you pick from this drive, and none are picked yet.{" "}
            <Link href={`${base}?tab=streams`} className="underline underline-offset-4">
              Choose files
            </Link>
          </Notice>
        </div>
      ) : null}
      {tab === "overview" ? <Overview source={source} orgId={membership.org_id} canWrite={canWrite} /> : null}
      {tab === "streams" ? <Streams source={source} orgId={membership.org_id} canWrite={canWrite} /> : null}
      {tab === "schedule" ? <Schedule source={source} orgId={membership.org_id} canWrite={canWrite} /> : null}
      {tab === "tables" ? <Tables source={source} orgId={membership.org_id} canView={can(membership, "studio:read")} /> : null}
      {tab === "history" ? <History source={source} orgId={membership.org_id} cursor={sp.cursor} /> : null}
      {tab === "settings" ? (
        <div className="flex flex-col gap-4">
          {source.bridge ? <PlaceSettings source={source} orgId={membership.org_id} canWrite={canWrite} /> : null}
          {isSynced(source.channel) && !source.bridge ? <SyncedSettings source={source} orgId={membership.org_id} canWrite={canWrite} /> : null}
          <SourceSettings source={source} canWrite={canWrite} update={updateSource} />
        </div>
      ) : null}
    </>
  );
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="mt-0.5 font-medium">{children}</dd>
    </div>
  );
}

/** The provider an OAuth source signs in with, from its connector's spec; none for any other source. */
async function providerOf(source: Source, orgId: string): Promise<string | undefined> {
  const how = source.api ?? source.database;
  if (how?.auth_type !== "oauth2" || !/^[a-z][a-z0-9_]{1,47}$/.test(how.connector)) return undefined;
  const connector = await call<Connector>(`/v1/connectors/${how.connector}`, { org: orgId });
  return connector.ok ? (oauthAuth(connector.data)?.provider ?? undefined) : undefined;
}

async function Overview({ source, orgId, canWrite }: { source: Source; orgId: string; canWrite: boolean }) {
  const provider = await providerOf(source, orgId);
  const last = source.last_run;
  const lastStatus = last ? runStatus(last) : undefined;
  const synced = isSynced(source.channel);
  const database = source.database ?? undefined;
  const api = source.api ?? database; // how it signs in: an app's or a database's
  const bridge = source.bridge ?? undefined;
  const lastReason = last ? runReason(last.reason, source.channel, bridge?.adapter ?? database?.connector) : undefined;
  return (
    <div className="grid gap-4 md:grid-cols-2">
      <Card>
        <CardHeader>
          <CardTitle>At a glance</CardTitle>
        </CardHeader>
        <CardContent>
          <dl className="grid grid-cols-2 gap-4 text-sm">
            {synced ? (
              <Fact label={database || bridge ? "Rows read" : "Records read"}>{formatNumber(source.rows)}</Fact>
            ) : (
              <>
                <Fact label="Files received">{formatNumber(source.files)}</Fact>
                <Fact label="Rows read">{formatNumber(source.rows)}</Fact>
              </>
            )}
            <Fact label={synced && !bridge ? "Syncs" : "Runs"}>{formatNumber(source.runs)}</Fact>
            <Fact label="Problems in the last 7 days">{formatNumber(source.problems)}</Fact>
            <Fact label={synced ? "Last successful sync" : "Last successful run"}>
              {source.last_success_at ? relativeTime(source.last_success_at) : "Never"}
            </Fact>
            <Fact label="Freshness">
              <FreshnessFact source={source} />
            </Fact>
            {source.schedule ? <Fact label="Syncs">{scheduleText(source.schedule)}</Fact> : null}
          </dl>
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>How data arrives</CardTitle>
        </CardHeader>
        <CardContent className="flex flex-col gap-3 text-sm">
          <p>{sourceChannel(source.channel).how}</p>
          {bridge ? <OnComputer source={source} bridge={bridge} canWrite={canWrite} /> : null}
          {api ? (
            <>
              <dl className="grid grid-cols-2 gap-4">
                <Fact label={database ? "Database" : "App"}>{connectorLabel(api.connector)}</Fact>
                <Fact label="Signed in with">{provider ? `${providerLabel(provider)} sign-in` : authLabel(api.auth_type)}</Fact>
                <Fact label="Credential">
                  {api.credential
                    ? `Held${api.credential_updated_at ? `, saved ${relativeTime(api.credential_updated_at)}` : ""}`
                    : api.auth_type === "oauth2"
                      ? `None: sign in to ${database ? connectorLabel(database.connector) : "the app"}`
                      : "None: save one in Settings"}
                </Fact>
                {database ? (
                  <>
                    <Fact label="Tables read">{formatNumber(database.tables.length)}</Fact>
                    <Fact label="Reached">{database.ssh ? "Through your SSH server" : "Directly"}</Fact>
                    <Fact label="Trusted by">{trustText(database.tls, Boolean(database.ssh))}</Fact>
                  </>
                ) : (
                  <Fact label="Streams read">{formatNumber(source.api?.streams.length ?? 0)}</Fact>
                )}
              </dl>
              {source.status === "needs_reauth" && api.credential ? (
                <Notice tone="danger">
                  {api.auth_type === "oauth2"
                    ? `${database ? connectorLabel(database.connector) : "The app"} stopped accepting DCS's sign-in. Sign in again.`
                    : api.auth_type === "generated_key_pair"
                      ? `${connectorLabel(api.connector)} stopped accepting DCS's key. Give it the key again, as Settings shows it.`
                      : `The ${database ? "database" : "app"} stopped accepting the credential. Save a new one in Settings.`}
                </Notice>
              ) : null}
              {canWrite && provider && needsSignIn(source) ? (
                <SignInControl sourceId={source.id} provider={provider} start={startSignIn} />
              ) : null}
              {canWrite ? (
                <SyncControls
                  sourceId={source.id}
                  channel={source.channel}
                  connector={database?.connector}
                  ready={source.status === "active" && api.credential && database?.tables.length !== 0 && !unconfirmed(database)}
                  sync={syncSource}
                  check={checkSource}
                />
              ) : null}
            </>
          ) : null}
          {source.status === "paused" ? (
            <Notice tone="warning">
              {synced ? "This source is paused: it is not synced." : "This source is paused: it takes no new files."}
            </Notice>
          ) : null}
          {["upload", "email", "sftp"].includes(source.channel) ? (
            <Link href="/sources/upload" className="w-fit text-primary hover:underline">
              {source.channel === "upload" ? "Upload files" : source.channel === "email" ? "See the e-mail-in address" : "Manage SFTP keys"}
            </Link>
          ) : null}
        </CardContent>
      </Card>
      <Card className="md:col-span-2">
        <CardHeader>
          <CardTitle>Latest run</CardTitle>
        </CardHeader>
        <CardContent className="text-sm">
          {last && lastStatus ? (
            <div className="flex flex-wrap items-center gap-3">
              <Badge tone={lastStatus.tone}>{lastStatus.label}</Badge>
              <span>{readsFile(last, source.channel) ? (last.filename ?? "—") : triggerLabel(last, source.channel)}</span>
              <span className="text-muted-foreground">{relativeTime(last.created_at)}</span>
              {synced && last.rows !== null ? (
                <span className="text-muted-foreground">
                  {formatNumber(last.rows)} {database || bridge ? "rows" : "records"}
                </span>
              ) : null}
              {lastReason ? <span className="text-muted-foreground">{lastReason.title}</span> : null}
              <Link href={`/sources/${source.id}/runs/${last.id}`} className="ml-auto text-primary hover:underline">
                Details
              </Link>
            </div>
          ) : (
            <p className="text-muted-foreground">No runs yet.</p>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

/** What is read on which paired computer, and how that computer stands (P5-T8b, ADR-0164). */
function OnComputer({ source, bridge, canWrite }: { source: Source; bridge: BridgeSource; canWrite: boolean }) {
  const machine = machineState(bridge.machine, bridge.adapter);
  const folder = isFolder(bridge.adapter);
  const tables = bridge.tables ?? undefined; // a database's
  const readable = bridge.machine !== null && bridge.machine.state !== null; // still paired, and still allowed there
  return (
    <>
      <dl className="grid grid-cols-2 gap-4">
        {folder ? (
          <Fact label={adapterLabel(bridge.adapter)}>{bridge.machine?.label ?? "None"}</Fact>
        ) : tables ? (
          <>
            <Fact label={connectorLabel(bridge.engine ?? "")}>{bridge.machine?.label ?? "None"}</Fact>
            <Fact label="Tables read">{formatNumber(tables.length)}</Fact>
          </>
        ) : (
          <>
            <Fact label="Tally company">{bridge.company?.name ?? "None"}</Fact>
            <Fact label="Vouchers">{fromDayText(bridge.from_day)}</Fact>
          </>
        )}
        <Fact label="Computer">{bridge.machine?.hostname ?? "None"}</Fact>
        <Fact label="Now">
          <Badge tone={machine.tone}>{machine.label}</Badge>
        </Fact>
      </dl>
      {machine.help ? <Notice tone={machine.tone === "danger" ? "danger" : "warning"}>{machine.help}</Notice> : null}
      {canWrite ? (
        <SyncControls
          sourceId={source.id}
          channel={source.channel}
          ready={source.status === "active" && readable && tables?.length !== 0}
          sync={syncSource}
        />
      ) : null}
      <Link href="/sources/bridge" className="w-fit text-primary hover:underline">
        See the paired computers
      </Link>
    </>
  );
}

async function Tables({ source, orgId, canView }: { source: Source; orgId: string; canView: boolean }) {
  if (!canView) return <Notice>Your role cannot open datasets. Ask an owner or admin for Data Studio access.</Notice>;
  const qs = new URLSearchParams({ source_id: source.id, limit: "100" });
  const page = await call<DatasetList>(`/v1/datasets?${qs}`, { org: orgId, service: "data" });
  if (!page.ok) return <ApiState result={page} returnTo={`/sources/${source.id}?tab=tables`} />;
  const items = page.data.items;
  if (items.length === 0) {
    return chosenTables(source) ? (
      <EmptyState title="No datasets yet" description="Each table DCS reads becomes a dataset once a sync has brought it in." />
    ) : (
      <EmptyState title="No tables yet" description="Tables appear here once a file from this source has been read." />
    );
  }
  return (
    <>
      <Table aria-label="Tables from this source">
        <THead>
          <TR>
            <TH>Table</TH>
            <TH className="text-right">Rows</TH>
            <TH className="text-right">Columns</TH>
            <TH>Read as</TH>
            <TH>Added</TH>
          </TR>
        </THead>
        <TBody>
          {items.map((d) => (
            <TR key={d.id}>
              <TD>
                <Link href={`/studio/datasets/${d.id}`} className="font-medium text-primary hover:underline">
                  {d.name}
                </Link>
              </TD>
              <TD className="text-right tabular-nums">{formatNumber(d.row_count)}</TD>
              <TD className="text-right tabular-nums">{formatNumber(d.column_count)}</TD>
              <TD>{parserLabel(d.parser)}</TD>
              <TD>{relativeTime(d.created_at)}</TD>
            </TR>
          ))}
        </TBody>
      </Table>
      {page.data.next_cursor ? (
        <p className="mt-3 text-sm text-muted-foreground">
          Showing the newest 100 tables.{" "}
          <Link href="/studio/datasets" className="text-primary hover:underline">
            See all datasets
          </Link>
        </p>
      ) : null}
    </>
  );
}

async function History({ source, orgId, cursor }: { source: Source; orgId: string; cursor?: string }) {
  const qs = new URLSearchParams({ limit: "30" });
  if (cursor && UUID.test(cursor)) qs.set("cursor", cursor);
  const page = await call<SourceRunPage>(`/v1/sources/${source.id}/runs?${qs}`, { org: orgId });
  if (!page.ok) return <ApiState result={page} returnTo={`/sources/${source.id}?tab=history`} />;
  const runs = page.data.items;
  const api = isSynced(source.channel);
  const database = source.channel === "database";
  // a drive's and a paired computer's syncs hand files over, and each file is a run too
  const files = !api || runs.some((r) => readsFile(r, source.channel));
  const rows = !api || database || source.channel === "bridge";
  if (runs.length === 0) {
    return <EmptyState title="No runs yet" description={api ? "Each sync is one run." : "Each file this source receives is one run."} />;
  }
  return (
    <>
      <Table aria-label="Sync history">
        <THead>
          <TR>
            <TH>When</TH>
            {files ? <TH>File</TH> : null}
            <TH>How</TH>
            <TH>Status</TH>
            <TH className="text-right">Tables</TH>
            <TH className="text-right">{rows ? "Rows" : "Records"}</TH>
            <TH>
              <span className="sr-only">Details</span>
            </TH>
          </TR>
        </THead>
        <TBody>
          {runs.map((r) => {
            const st = runStatus(r);
            const reason = runReason(r.reason, source.channel, source.bridge?.adapter ?? source.database?.connector);
            return (
              <TR key={r.id}>
                <TD title={formatDateTime(r.created_at)}>{relativeTime(r.created_at)}</TD>
                {files ? <TD className="max-w-xs truncate">{r.filename ?? "—"}</TD> : null}
                <TD className="text-muted-foreground">{triggerLabel(r, source.channel)}</TD>
                <TD>
                  <Badge tone={st.tone}>{st.label}</Badge>
                  {reason ? <div className="text-xs text-muted-foreground">{reason.title}</div> : null}
                </TD>
                <TD className="text-right tabular-nums">{r.datasets ?? "—"}</TD>
                <TD className="text-right tabular-nums">{r.rows !== null ? formatNumber(r.rows) : "—"}</TD>
                <TD className="text-right">
                  <Link href={`/sources/${source.id}/runs/${r.id}`} className="text-primary hover:underline">
                    {r.retryable ? "Details · can run again" : "Details"}
                  </Link>
                </TD>
              </TR>
            );
          })}
        </TBody>
      </Table>
      {page.data.next_cursor ? (
        <div className="mt-4 flex justify-end">
          <Button asChild variant="outline" size="sm">
            <Link href={`/sources/${source.id}?tab=history&cursor=${encodeURIComponent(page.data.next_cursor)}`}>Older runs</Link>
          </Button>
        </div>
      ) : null}
    </>
  );
}

// The streams the source's connector offers, and which it reads (P4-T9a): `discover` reads the spec, never the app.
// A database's are its tables, as DCS last found them (P5-T8a): the page asks nothing of the database itself, but for
// one on a paired computer that nobody has looked into yet (P5-T5b): S-07 leads here once it is a source.
async function Streams({ source, orgId, canWrite }: { source: Source; orgId: string; canWrite: boolean }) {
  const chosen = chosenTables(source);
  if (chosen) {
    const held = await call<SourceTables>(`/v1/sources/${source.id}/tables`, { org: orgId });
    if (!held.ok) return <ApiState result={held} returnTo={`/sources/${source.id}?tab=streams`} />;
    return (
      <div className="flex max-w-3xl flex-col gap-3">
        <p className="text-sm text-muted-foreground">
          The tables and views {source.bridge ? "the database's" : "DCS's"} user may read, and those DCS reads. Each becomes a
          dataset. DCS knows them by name and type only: it reads the rows of the ones you choose.
        </p>
        <DatabaseTables
          sourceId={source.id}
          initial={held.data}
          connector={source.database?.connector}
          office={source.bridge?.adapter}
          chosen={chosen}
          canWrite={canWrite}
          lookFirst={Boolean(source.bridge?.machine) && canWrite && held.data.looked_at === null}
          look={lookIntoDatabase}
          found={foundTables}
          columns={tableColumns}
          save={updateConnection}
        />
      </div>
    );
  }
  if (source.api && DRIVE_CONNECTORS.has(source.api.connector)) {
    return (
      <DriveFiles
        sourceId={source.id}
        label={driveLabel(source.api.connector)}
        initial={picksOf(source.api.files)}
        canWrite={canWrite}
        picker={drivePicker}
        browse={browseDrive}
        save={saveDriveFiles}
      />
    );
  }
  const found = await call<SourceDiscover>(`/v1/sources/${source.id}/discover`, { method: "POST", org: orgId });
  if (!found.ok) return <ApiState result={found} returnTo={`/sources/${source.id}?tab=streams`} />;
  return (
    <div className="flex max-w-2xl flex-col gap-3">
      <p className="text-sm text-muted-foreground">
        What DCS reads from {connectorLabel(found.data.connector)} (connector version {found.data.version}). Each stream
        becomes a table; one read from where the last sync stopped brings only new and changed records.
      </p>
      <StreamSettings sourceId={source.id} streams={found.data.streams} canWrite={canWrite} save={updateConnection} />
    </div>
  );
}

function FreshnessFact({ source }: { source: Source }) {
  const view = freshnessView(source);
  const since = source.freshness?.stale_since;
  return (
    <span className="flex flex-col items-start gap-1">
      {view.tone === "neutral" ? view.label : <Badge tone={view.tone}>{view.label}</Badge>}
      {since ? <span className="text-xs font-normal text-muted-foreground">Since {relativeTime(since)}</span> : null}
      {view.detail ? <span className="text-xs font-normal text-muted-foreground">{view.detail}</span> : null}
    </span>
  );
}

// How often an API or database source syncs (P4-T6a, ADR-0125): the API says what runs, the form what may. Below it, its webhooks
// when its connector takes them (P4-T6c, ADR-0127).
async function Schedule({ source, orgId, canWrite }: { source: Source; orgId: string; canWrite: boolean }) {
  if (!source.schedule) return <EmptyState title="No schedule" description="Only app connections, databases and paired computers sync on a schedule." />;
  const api = source.api;
  const connector = api && /^[a-z][a-z0-9_]{1,47}$/.test(api.connector) ? await call<Connector>(`/v1/connectors/${api.connector}`, { org: orgId }) : undefined;
  const hooks = connector?.ok ? connector.data.webhooks : undefined;
  return (
    <div className="flex max-w-2xl flex-col gap-6">
      <div className="flex flex-col gap-3">
        <p className="text-sm text-muted-foreground">
          A scheduled sync reads what changed since the last one, as Sync now does. A paused source keeps its schedule and
          syncs again when resumed.
        </p>
        {source.bridge ? (
          <p className="text-sm text-muted-foreground">
            {isFolder(source.bridge.adapter)
              ? "While the computer is off, nothing is read and nothing is lost: DCS looks at the folder again once it is on. A sync every day, or less often, runs at night, so the computer has to be on then, or DCS waits for it."
              : isDatabase(source.bridge.adapter)
                ? "A sync every day, or less often, runs at night, when nobody waits for the database. Leave the computer on overnight. If it was off, DCS waits for it, and reads slowly during the next day once it is on."
                : "A sync every day, or less often, runs at night, when nobody works in Tally. Leave the computer on and the company open in Tally overnight. If that was not so, DCS waits, and reads it slowly during the next day, once the computer is on and the company open."}
          </p>
        ) : null}
        <ScheduleSettings sourceId={source.id} schedule={source.schedule} canWrite={canWrite} save={updateSchedule} />
      </div>
      {api && hooks ? (
        <WebhookSettings
          sourceId={source.id}
          app={connectorLabel(api.connector)}
          hooks={hooks}
          webhook={api.webhook}
          canWrite={canWrite}
          create={createWebhookSecret}
        />
      ) : null}
    </div>
  );
}

// A paired computer's source: where its company is read, and from which day (P5-T8b), or which folder (P5-T5d) or
// database (P5-T5b; an Access file or an ODBC data source: P5-T5c).
async function PlaceSettings({ source, orgId, canWrite }: { source: Source; orgId: string; canWrite: boolean }) {
  if (!source.bridge) return null;
  const agents = await call<BridgeAgent[]>("/v1/bridge/agents", { org: orgId });
  if (!agents.ok) return <ApiState result={agents} returnTo={`/sources/${source.id}?tab=settings`} />;
  return (
    <BridgeSettings
      sourceId={source.id}
      bridge={source.bridge}
      places={placesOf(source.bridge.adapter, agents.data, source.bridge.engine)}
      canWrite={canWrite}
      save={updateBridgeSettings}
    />
  );
}

// A synced source's settings and credential (P4-T9a): the form is drawn from its connector's spec.
async function SyncedSettings({ source, orgId, canWrite }: { source: Source; orgId: string; canWrite: boolean }) {
  const id = (source.api ?? source.database)?.connector;
  if (!id || !/^[a-z][a-z0-9_]{1,47}$/.test(id)) return null;
  const connector = await call<Connector>(`/v1/connectors/${id}`, { org: orgId });
  if (!connector.ok) return <ApiState result={connector} returnTo={`/sources/${source.id}?tab=settings`} />;
  if (source.database) {
    return (
      <DatabaseConnection
        source={source}
        connector={connector.data}
        canWrite={canWrite}
        save={updateConnection}
        certificate={serverCertificate}
        hostKey={sshHostKey}
        newKey={makeKeyPair}
        startSignIn={startSignIn}
      />
    );
  }
  return (
    <ConnectionSettings
      source={source}
      connector={connector.data}
      canWrite={canWrite}
      save={updateConnection}
      startSignIn={startSignIn}
    />
  );
}
