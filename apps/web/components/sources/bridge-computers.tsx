"use client";

/**
 * S-07 (P5-T8b, ADR-0164): the computers paired with DCS, the Tally companies open on one, the folders (P5-T5d,
 * ADR-0168) and databases (P5-T5b, ADR-0178) its owner offers, and a code to pair another.
 * DCS is told a name and a state for what a computer's owner allows, never an address or a password. A pairing code is
 * shown once and kept in memory until a computer used it or the person is done with it. Companies are asked for when somebody asks: Tally
 * names only the ones open at that moment.
 */
import type {
  BridgeAgent,
  BridgeInstaller,
  BridgeInstallers,
  BridgePairingCode,
  BridgeResource,
  BridgeSourceIn,
  TallyCompanies,
  TallyCompany,
} from "@dcs/api-client";
import {
  Badge,
  Button,
  buttonVariants,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  EmptyState,
  Field,
  Input,
  Notice,
  relativeTime,
} from "@dcs/ui";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useId, useState, useTransition } from "react";

import type { CompaniesResult, ConnectedResult, PairingResult, RevokeResult } from "@/app/(app)/sources/actions";
import {
  adapterLabel,
  agentState,
  codeText,
  companiesMessage,
  companyBody,
  dayText,
  FIRST_DAY,
  installerLabel,
  installersFor,
  isDatabase,
  isFolder,
  localDay,
  placeBody,
  resourceState,
  systemText,
} from "@/lib/bridge";
import { connectorLabel, SOURCE_NAME_MAX } from "@/lib/connectors";
import { formatBytes } from "@/lib/ingest";
import { chosenTables } from "@/lib/sources";

type Ask = (agentId: string, resourceId: string) => Promise<CompaniesResult>;
type Connect = (body: BridgeSourceIn) => Promise<ConnectedResult>;

// ---------------------------------------------------------------- pairing

const STEPS = [
  { title: "Make a pairing code here, and type it there", text: "DCS Bridge has a page of its own on that computer, which asks for the code." },
  { title: "On that page, allow what DCS may read", text: "DCS reads only what you allow there. Addresses and passwords never leave the computer." },
  {
    title: "Choose on this page what DCS reads",
    text: "A folder or a database at any time, a Tally company while it is open: Tally names only the companies that are open.",
  },
];

function InstallerLink({ file, main }: { file: BridgeInstaller; main?: boolean }) {
  return (
    <a href={file.url} className={buttonVariants({ variant: main ? "default" : "outline", size: "sm" })}>
      Download for {installerLabel(file)}
      <span className="font-normal opacity-80">{formatBytes(file.size_bytes)}</span>
    </a>
  );
}

/** The first step: the newest release's installers (P5-T6a, ADR-0181), or who has them while DCS offers none here. */
function Install({ installers }: { installers?: BridgeInstallers }) {
  const { windows, linux } = installersFor(installers?.files ?? []);
  const files = [...windows, ...linux];
  return (
    <li>
      <span className="font-medium">Install DCS Bridge on the computer where the software runs</span>
      {files.length === 0 ? (
        <span className="block text-muted-foreground">
          Its installer is not on this page yet. Ask the DCS team for it, for Windows or Linux.
        </span>
      ) : (
        <div className="mt-1 flex flex-col gap-2">
          <span className="text-muted-foreground">
            Version {installers?.version}, for 64-bit Windows 10, Windows Server 2016 and newer, or Linux. Installing needs an
            administrator of that computer. It then updates itself.
          </span>
          <div className="flex flex-wrap gap-2">
            {files.map((file) => (
              <InstallerLink key={file.name} file={file} main={file.os === "windows"} />
            ))}
          </div>
          <details>
            <summary className="cursor-pointer text-muted-foreground">Check a downloaded file</summary>
            <p className="mt-1 text-muted-foreground">
              Its SHA-256 must be the one below. On Windows, PowerShell shows it with <code>Get-FileHash</code> and the file&apos;s
              name; on Linux, <code>sha256sum</code> does.
            </p>
            <dl className="mt-2 flex flex-col gap-2">
              {files.map((file) => (
                <div key={file.name}>
                  <dt className="text-xs">{file.name}</dt>
                  <dd className="break-all font-mono text-xs text-muted-foreground">{file.sha256}</dd>
                </div>
              ))}
            </dl>
          </details>
        </div>
      )}
    </li>
  );
}

export interface PairComputerProps {
  create: () => Promise<PairingResult>;
  installers?: BridgeInstallers;
  /** The IDs of the computers there are: a new one has used the code. */
  computers?: readonly string[];
}

export function PairComputer({ create, installers, computers = [] }: PairComputerProps) {
  const [made, setMade] = useState<BridgePairingCode & { before: readonly string[] }>();
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string>();
  const [pending, startTransition] = useTransition();
  const used = made !== undefined && computers.some((id) => !made.before.includes(id));

  function make() {
    setError(undefined);
    setCopied(false);
    startTransition(async () => {
      const result = await create();
      if (result.ok) setMade({ ...result.code, before: computers });
      else setError(result.error);
    });
  }

  async function copy(code: string) {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setError("Could not copy. Select the code and copy it yourself.");
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Pair a computer</CardTitle>
        <CardDescription>Once for each computer whose software DCS should read.</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <ol className="flex list-decimal flex-col gap-3 pl-5 text-sm">
          <Install installers={installers} />
          {STEPS.map((step) => (
            <li key={step.title}>
              <span className="font-medium">{step.title}</span>
              <span className="block text-muted-foreground">{step.text}</span>
            </li>
          ))}
        </ol>
        {error ? <Notice tone="danger">{error}</Notice> : null}
        {used ? <Notice tone="success">The computer is paired, and listed above. Another one needs a new code.</Notice> : null}
        {made && !used ? (
          <Notice tone="warning">
            <p className="font-medium">Type this code on the computer. DCS shows it only now.</p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <code
                className="rounded-md bg-background px-3 py-1.5 text-lg font-semibold tracking-widest text-foreground"
                data-testid="pairing-code"
              >
                {codeText(made.code)}
              </code>
              <Button size="sm" variant="outline" onClick={() => void copy(codeText(made.code))}>
                {copied ? "Copied" : "Copy code"}
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setMade(undefined)}>
                Done
              </Button>
            </div>
            <p className="mt-2">
              It pairs one computer, and works until{" "}
              {new Date(made.expires_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}. The computer appears
              above within a minute or so.
            </p>
          </Notice>
        ) : (
          <Button className="w-fit" disabled={pending} onClick={make}>
            {pending ? "Making a code…" : "Make a pairing code"}
          </Button>
        )}
      </CardContent>
    </Card>
  );
}

// ---------------------------------------------------------------- the computers

export interface PairedComputersProps {
  agents: BridgeAgent[];
  canWrite: boolean;
  companies: Ask;
  connect: Connect;
  revoke: (agentId: string) => Promise<RevokeResult>;
}

export function PairedComputers({ agents, canWrite, companies, connect, revoke }: PairedComputersProps) {
  return (
    <section aria-labelledby="computers-heading" className="flex flex-col gap-3">
      <h2 id="computers-heading" className="text-lg font-semibold">
        Paired computers
      </h2>
      {agents.length === 0 ? (
        <EmptyState
          title="No computers paired yet"
          description={canWrite ? "Pair the computer your software runs on, below." : "Owners, admins and data managers can pair one."}
        />
      ) : (
        agents.map((agent) => (
          <Computer key={agent.id} agent={agent} canWrite={canWrite} companies={companies} connect={connect} revoke={revoke} />
        ))
      )}
    </section>
  );
}

function Computer({ agent, canWrite, companies, connect, revoke }: Omit<PairedComputersProps, "agents"> & { agent: BridgeAgent }) {
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string>();
  const [pending, startTransition] = useTransition();
  const heading = useId();
  const state = agentState(agent);

  function remove() {
    setError(undefined);
    startTransition(async () => {
      const result = await revoke(agent.id);
      if (!result.ok) setError(result.error);
      setConfirming(false);
    });
  }

  return (
    <Card role="group" aria-labelledby={heading}>
      <CardHeader>
        <div className="flex flex-wrap items-center gap-3">
          <CardTitle id={heading}>{agent.hostname}</CardTitle>
          <Badge tone={state.tone}>{state.label}</Badge>
        </div>
        <CardDescription>
          {systemText(agent)} · DCS Bridge {agent.version} · paired {relativeTime(agent.paired_at)} · last heard{" "}
          {relativeTime(agent.last_seen_at)}
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4 text-sm">
        {agent.resources.length === 0 ? (
          <p className="text-muted-foreground">
            Its owner allows DCS nothing yet. On that computer, open the DCS Bridge page and allow what DCS may read.
          </p>
        ) : (
          <ul aria-label={`What DCS may read on ${agent.hostname}`} className="flex flex-col divide-y rounded-md border">
            {agent.resources.map((r) => (
              <Resource key={r.id} agent={agent} resource={r} canWrite={canWrite} companies={companies} connect={connect} />
            ))}
          </ul>
        )}
        {error ? <Notice tone="danger">{error}</Notice> : null}
        {canWrite && confirming ? (
          <Notice tone="warning">
            <p className="font-medium">Remove {agent.hostname}?</p>
            <p className="mt-1">
              DCS disconnects it at once. What it reads stops arriving until you choose another computer for it, and using
              this one again needs a new pairing code. Data already in DCS stays.
            </p>
            <div className="mt-2 flex flex-wrap gap-2">
              <Button size="sm" variant="destructive" disabled={pending} onClick={remove}>
                Remove the computer
              </Button>
              <Button size="sm" variant="outline" disabled={pending} onClick={() => setConfirming(false)}>
                Keep it
              </Button>
            </div>
          </Notice>
        ) : canWrite ? (
          <Button size="sm" variant="ghost" className="w-fit" onClick={() => setConfirming(true)}>
            Remove this computer
          </Button>
        ) : null}
      </CardContent>
    </Card>
  );
}

function Resource({
  agent,
  resource,
  canWrite,
  companies,
  connect,
}: {
  agent: BridgeAgent;
  resource: BridgeResource;
  canWrite: boolean;
  companies: Ask;
  connect: Connect;
}) {
  const [answer, setAnswer] = useState<TallyCompanies>();
  const [error, setError] = useState<string>();
  const [pending, startTransition] = useTransition();
  const state = resourceState(resource.state, resource.adapter);
  const tally = resource.adapter === "tally";
  const direct = isFolder(resource.adapter) || isDatabase(resource.adapter); // a source by itself: nothing to list first
  const kind = resource.engine ? connectorLabel(resource.engine) : adapterLabel(resource.adapter);
  const message = answer ? companiesMessage(answer) : undefined;

  function ask() {
    setError(undefined);
    startTransition(async () => {
      const result = await companies(agent.id, resource.id);
      if (result.ok) setAnswer(result.answer);
      else setError(result.error);
    });
  }

  return (
    <li className="flex flex-col gap-3 p-3">
      <div className="flex flex-wrap items-center gap-3">
        <span className="font-medium">{resource.label}</span>
        {resource.label === kind ? null : <span className="text-muted-foreground">{kind}</span>}
        {agent.online ? <Badge tone={state.tone}>{state.label}</Badge> : null}
        {tally && canWrite ? (
          <Button size="sm" variant="outline" className="ml-auto" disabled={pending} onClick={ask}>
            {pending ? "Asking the computer…" : answer ? "Ask again" : "Show companies"}
          </Button>
        ) : null}
      </div>
      {direct ? <Direct place={{ agent_id: agent.id, resource_id: resource.id }} resource={resource} canWrite={canWrite} connect={connect} /> : null}
      {tally || direct ? null : <p className="text-muted-foreground">DCS cannot read this kind of software yet.</p>}
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {message ? (
        <Notice tone={message.tone}>
          <p className="font-medium">{message.title}</p>
          <p className="mt-1">{message.help}</p>
        </Notice>
      ) : null}
      {answer && answer.companies.length > 0 ? (
        <>
          <ul aria-label={`Companies open in ${resource.label}`} className="flex flex-col divide-y rounded-md border">
            {answer.companies.map((c) => (
              <Company key={c.guid} place={{ agent_id: agent.id, resource_id: resource.id }} company={c} connect={connect} />
            ))}
          </ul>
          <p className="text-xs text-muted-foreground">A company missing here is not open in Tally: open it there and ask again.</p>
        </>
      ) : null}
    </li>
  );
}

/** Makes a source of what was chosen, and goes to its first sync, or to a database's tables: none is read unchosen. */
function useConnect(connect: Connect) {
  const router = useRouter();
  const [failed, setFailed] = useState<{ error: string; sourceId?: string }>();
  const [pending, startTransition] = useTransition();

  function start(body: BridgeSourceIn) {
    startTransition(async () => {
      const result = await connect(body);
      if (!result.ok) setFailed(result);
      else if (chosenTables(result.source)) router.push(`/sources/${result.source.id}?tab=streams`);
      else router.push(`/sources/${result.source.id}${result.runId ? `/runs/${result.runId}` : ""}`);
    });
  }
  return { failed, pending, start, clear: () => setFailed(undefined) };
}

function Problem({ text }: { text?: string }) {
  return text ? (
    <p role="alert" className="text-xs text-destructive">
      {text}
    </p>
  ) : null;
}

/** The end of a form that makes a source: why it was refused, with the source that has it already, and its buttons. */
function StartReading({
  failed,
  pending,
  label = "Start reading",
  cancel,
}: {
  failed?: { error: string; sourceId?: string };
  pending: boolean;
  label?: string;
  cancel: () => void;
}) {
  return (
    <>
      {failed ? (
        <Notice tone="danger">
          {failed.error}{" "}
          {failed.sourceId ? (
            <Link href={`/sources/${failed.sourceId}`} className="underline underline-offset-4">
              Open that source
            </Link>
          ) : null}
        </Notice>
      ) : null}
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" disabled={pending}>
          {pending ? "Starting…" : label}
        </Button>
        <Button type="button" size="sm" variant="outline" disabled={pending} onClick={cancel}>
          Cancel
        </Button>
      </div>
    </>
  );
}

/** A folder or a database made a source. Its place on the computer is not known here: only what its owner calls it. */
function Direct({
  place,
  resource,
  canWrite,
  connect,
}: {
  place: { agent_id: string; resource_id: string };
  resource: BridgeResource;
  canWrite: boolean;
  connect: Connect;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(resource.label);
  const [error, setError] = useState<string>();
  const { failed, pending, start, clear } = useConnect(connect);
  const database = isDatabase(resource.adapter);

  function submit(e: FormEvent) {
    e.preventDefault();
    clear();
    const made = placeBody(place, name);
    setError("errors" in made ? made.errors.name : undefined);
    if ("body" in made) start(made.body);
  }

  if (resource.source_id) {
    return (
      <Link href={`/sources/${resource.source_id}`} className="w-fit text-primary hover:underline">
        DCS reads it already
      </Link>
    );
  }
  if (!canWrite) return null;
  if (!open) {
    return (
      <Button size="sm" className="w-fit" aria-label={`Read ${resource.label}`} onClick={() => setOpen(true)}>
        {database ? "Read this database" : "Read this folder"}
      </Button>
    );
  }
  return (
    <form onSubmit={submit} className="flex flex-col gap-3" aria-label={`Read ${resource.label}`} noValidate>
      <Field label="Name in DCS" htmlFor={id}>
        <Input id={id} value={name} maxLength={SOURCE_NAME_MAX} aria-invalid={Boolean(error)} onChange={(e) => setName(e.target.value)} />
      </Field>
      <Problem text={error} />
      <p className="text-xs text-muted-foreground">
        {database
          ? "Next, DCS asks the computer which tables the database has, and you choose the ones it reads. It reads no row of the others, and changes nothing in the database."
          : "DCS reads the files that are there now, and after that each new or changed one, on the source's own schedule. It changes and deletes nothing in the folder. Which files count is set on the DCS Bridge page on that computer."}
      </p>
      <StartReading failed={failed} pending={pending} label={database ? "Choose its tables" : undefined} cancel={() => setOpen(false)} />
    </form>
  );
}

function Company({
  place,
  company,
  connect,
}: {
  place: { agent_id: string; resource_id: string };
  company: TallyCompany;
  connect: Connect;
}) {
  const fields = useId();
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(company.name);
  const [fromDay, setFromDay] = useState("");
  const [errors, setErrors] = useState<{ name?: string; from_day?: string }>({});
  const { failed, pending, start, clear } = useConnect(connect);

  function submit(e: FormEvent) {
    e.preventDefault();
    clear();
    const made = companyBody({ place, company, name, fromDay, today: localDay() });
    setErrors("errors" in made ? made.errors : {});
    if ("body" in made) start(made.body);
  }

  return (
    <li className="flex flex-col gap-3 p-3">
      <div className="flex flex-wrap items-center gap-3">
        <div>
          <div className="font-medium">{company.name}</div>
          {company.books_from ? <div className="text-xs text-muted-foreground">Books from {dayText(company.books_from)}</div> : null}
        </div>
        {company.source_id ? (
          <Link href={`/sources/${company.source_id}`} className="ml-auto text-primary hover:underline">
            DCS reads it already
          </Link>
        ) : open ? null : (
          <Button size="sm" className="ml-auto" aria-label={`Read ${company.name}`} onClick={() => setOpen(true)}>
            Read this company
          </Button>
        )}
      </div>
      {open && !company.source_id ? (
        <form onSubmit={submit} className="flex flex-col gap-3" aria-label={`Read ${company.name}`} noValidate>
          <Field label="Name in DCS" htmlFor={`${fields}-name`}>
            <Input
              id={`${fields}-name`}
              value={name}
              maxLength={SOURCE_NAME_MAX}
              aria-invalid={Boolean(errors.name)}
              onChange={(e) => setName(e.target.value)}
            />
          </Field>
          <Problem text={errors.name} />
          <Field
            label="Vouchers from (optional)"
            htmlFor={`${fields}-from`}
            hint="Leave it empty for this financial year and the two before it. You can choose an earlier day later."
          >
            <Input
              id={`${fields}-from`}
              type="date"
              className="w-48"
              min={FIRST_DAY}
              max={localDay()}
              value={fromDay}
              aria-invalid={Boolean(errors.from_day)}
              onChange={(e) => setFromDay(e.target.value)}
            />
          </Field>
          <Problem text={errors.from_day} />
          <p className="text-xs text-muted-foreground">
            DCS reads its ledgers, items and vouchers, and changes nothing in Tally. Keep the company open: the first read
            starts now and takes the longest. After that DCS reads what changed, on the source&apos;s own schedule.
          </p>
          <StartReading failed={failed} pending={pending} cancel={() => setOpen(false)} />
        </form>
      ) : null}
    </li>
  );
}
