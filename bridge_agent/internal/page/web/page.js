// The local page (ADR-0161 §6). What it shows is always text: nothing here writes HTML.
"use strict";

const $ = (id) => document.getElementById(id);

// The key comes after the # of the link the installer or `dcs-bridge page` gives, and stays in this tab.
if (location.hash.length > 1) {
  sessionStorage.setItem("key", location.hash.slice(1));
  history.replaceState(null, "", "/");
}

const STATES = {
  not_paired: ["Not paired", "bad"],
  connecting: ["Connecting to DCS", ""],
  connected: ["Connected to DCS", "good"],
  waiting: ["Not connected", "bad"],
};

const PROBLEMS = {
  revoked: "Someone in your organisation removed this computer in DCS. What it had read was deleted. To use it again, pair it with a new code.",
  replaced: "Another computer connected with this one's identity. If this disk was copied, pair one of the two again.",
  agent_too_old: "This version of DCS Bridge is too old. Install the newest one from DCS.",
  organisation_not_active: "Your organisation is not active in DCS. Nothing is lost: the agent goes on when it is.",
  certificate_refused: "DCS does not know this computer any more. Pair it with a new code.",
  certificate_ended: "This computer was off for so long that its certificate ended. Pair it with a new code.",
  proxy_sign_in: "The proxy asks for a name and a password. Add them below, or ask your IT department to let DCS Bridge through without a sign-in.",
  proxy_refused: "The proxy refuses the connection to DCS. Your IT department has to allow it.",
  wrong_clock: "This computer's date or time is wrong. Set it right, and the agent connects.",
  not_the_relay: "Something between this computer and DCS opens encrypted connections, often a firewall or a virus scanner. Your IT department has to make an exception for DCS.",
  no_network: "DCS cannot be reached. Check this computer's internet connection.",
  relay_away: "DCS does not answer now. The agent tries again by itself.",
};

// How the agent stands with a new release. The version comes before these words.
const UPDATES = {
  UPDATE_PHASE_WAITING: "is ready. The agent changes over to it by itself at a quiet moment.",
  UPDATE_PHASE_INSTALLED: "runs now.",
  UPDATE_PHASE_ROLLED_BACK: "did not work on this computer, so the version before runs again. DCS has been told.",
  UPDATE_PHASE_REFUSED_SIGNATURE: "was refused: DCS did not sign it for this version. Install DCS Bridge anew from DCS.",
  UPDATE_PHASE_REFUSED_HASH: "did not arrive as DCS sent it. Something on the way may change downloads. The agent tries again.",
  UPDATE_PHASE_REFUSED_DOWNGRADE: "is not for this computer. Nothing changes.",
  UPDATE_PHASE_DOWNLOAD_FAILED: "could not be downloaded. The agent tries again.",
};

const ERRORS = {
  no_key: "This page opens only with its own link. Use the shortcut the installer made, or run “dcs-bridge page” as an administrator.",
  code_malformed: "A pairing code has eight letters and digits.",
  code_not_valid: "This code is not valid. It may be used up or older than 15 minutes: make a new one in DCS.",
  too_many_tries: "Too many codes were tried from this network. Wait an hour, then use a new code.",
  proxy_not_valid: "A proxy is written as name:port, for example proxy.office.example:8080.",
  see_the_log: "That did not work. The log below says why.",
};

const RESOURCES = {
  RESOURCE_STATE_UNKNOWN: "not tried yet",
  RESOURCE_STATE_READY: "ready",
  RESOURCE_STATE_UNREACHABLE: "does not answer: is it running?",
  RESOURCE_STATE_UNAUTHORIZED: "refuses the sign-in",
  RESOURCE_STATE_DRIVER_MISSING: "needs a driver that is not installed",
};

// What the same states mean for a folder.
const FOLDERS = {
  RESOURCE_STATE_UNREACHABLE: "cannot be found. Was it moved, or is the computer it is on switched off?",
  RESOURCE_STATE_UNAUTHORIZED:
    "cannot be opened. On Windows, give “NT SERVICE\\DCSBridge” the right to read it (the folder's Properties, Security); on Linux the user “dcs-bridge”. A shared folder may need a sign-in: remove it here and add it again with one.",
};

// And for a database.
const DATABASES = {
  RESOURCE_STATE_UNREACHABLE:
    "does not answer. Is its computer on, does the database accept connections from this one, and are the port and the database's name right?",
  RESOURCE_STATE_UNAUTHORIZED: "refuses the user or the password. Remove it here and add it again with the right ones.",
};

// And where one kind of database needs something done first.
const ENGINES = {
  DATABASE_ENGINE_MSSQL: {
    RESOURCE_STATE_UNREACHABLE:
      "does not answer. Is its computer on, and are the names of the computer, the instance and the database right? A new SQL Server Express answers no program over the network, not even one on its own computer. To change that, open “SQL Server Configuration Manager” there, enable TCP/IP under “Protocols” of the instance and restart SQL Server. For an instance with a name, “SQL Server Browser” has to run too.",
  },
};

// And for an Access file or an ODBC data source.
const DATA_SOURCES = {
  RESOURCE_STATE_UNREACHABLE:
    "cannot be opened. Was the file moved, does another program keep it to itself, or is the database switched off? Some drivers say the same of a wrong user or password.",
  RESOURCE_STATE_UNAUTHORIZED: "refuses the user or the password. Remove it here and add it again with the right ones.",
  RESOURCE_STATE_DRIVER_MISSING:
    "needs a driver this computer does not have. For an Access file install Microsoft's “Access Database Engine 2016 Redistributable”; for a data source, the driver its software came with.",
};

const OWN_WORDS = {
  ADAPTER_FILES: FOLDERS, ADAPTER_REPORT_SPOOL: FOLDERS, ADAPTER_SQL: DATABASES, ADAPTER_ODBC: DATA_SOURCES,
};

function standing(one) {
  return (ENGINES[one.engine] || {})[one.state] || (OWN_WORDS[one.adapter] || {})[one.state] || RESOURCES[one.state] || "";
}

function words(error) {
  return ERRORS[error.word] || PROBLEMS[error.word] || "That did not work. The log below says why.";
}

async function ask(method, path, body) {
  let answer;
  try {
    answer = await fetch(path, {
      method,
      headers: { Authorization: `Bearer ${sessionStorage.getItem("key") || ""}` },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw Object.assign(new Error("away"), { away: true });
  }
  if (path === "/api/log" && answer.ok) return answer.text();
  const said = await answer.json();
  if (!answer.ok) throw Object.assign(new Error(said.error), { word: said.error, words: said.words });
  return said;
}

function notice(text) {
  $("notice").textContent = text;
  $("notice").hidden = !text;
}

function make(tag, text, attributes = {}) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  return element;
}

const when = (at) => new Date(at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

function size(bytes) {
  if (bytes < 1024 * 1024) return `${Math.ceil(bytes / 1024)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

let shown = ""; // the lists are drawn again only when they change: someone may be on one of their buttons
let proxyTouched = false;
let paused = false;

function show(now) {
  $("all").hidden = false;
  $("machine").textContent = now.hostname;
  $("version").textContent = `Version ${now.version}`;
  const [state, tone] = STATES[now.state];
  $("state").textContent = now.paused && now.state === "connected" ? "Connected to DCS, paused" : state;
  $("dot").className = `dot ${tone}`;
  let problem = PROBLEMS[now.problem] || "";
  if (now.state === "waiting" && now.next_try) problem += ` Next try: ${when(now.next_try)}.`;
  $("problem").textContent = problem.trim();
  const release = now.update && UPDATES[now.update.phase];
  $("update").textContent = release ? `Version ${now.update.version} ${release}` : "";

  const facts = [];
  if (now.organisation) facts.push(["Organisation", now.organisation]);
  if (now.state !== "not_paired") {
    facts.push(["Working on", now.running_jobs === 1 ? "1 read" : `${now.running_jobs} reads`]);
    facts.push(["Waiting to be sent", size(now.waiting_bytes)]);
  }
  $("facts").replaceChildren(...facts.flatMap(([name, value]) => [make("dt", name), make("dd", value)]));

  paused = now.paused;
  $("pause").textContent = now.paused ? "Let DCS read again" : "Pause";
  $("pairing-help").textContent = now.agent_id
    ? `This computer is paired with ${now.organisation}. A code from another organisation moves it there, and empties the list below.`
    : "In DCS, open Sources, then Bridge, and make a pairing code. It works once, for 15 minutes.";

  const lists = JSON.stringify([now.resources, now.offers]);
  if (lists !== shown) {
    shown = lists;
    $("resources").replaceChildren(...now.resources.map(resource));
    $("none").hidden = now.resources.length > 0;
    if (!$("offers").childElementCount) $("offers").replaceChildren(...now.offers.map(offer));
  }

  if (!proxyTouched) {
    const own = now.proxy.choice !== "" && now.proxy.choice !== "direct";
    $("way").value = own ? "proxy" : now.proxy.choice;
    $("address").value = own ? now.proxy.choice : "";
    $("proxy-address").hidden = !own;
    if (now.proxy.password) $("proxy-help").textContent = "A sign-in is saved. Type the whole address again to change anything.";
  }
}

function resource(one) {
  const item = make("li");
  const about = make("div");
  about.append(make("strong", one.label), make("br"), make("span", `${one.place}: ${standing(one)}`, { class: "quiet" }));
  const remove = make("button", "Remove", { type: "button", class: "plain", "aria-label": `Remove ${one.label}` });
  remove.addEventListener("click", () => {
    if (confirm(`Stop DCS from reading “${one.label}”? What DCS has read stays in DCS.`)) {
      act(remove, () => ask("DELETE", `/api/resources/${encodeURIComponent(one.id)}`));
    }
  });
  item.append(about, remove);
  return item;
}

function offer(one, number) {
  const box = make("details");
  const form = make("form");
  const field = (name, title, value, type) => {
    const id = `offer-${number}-${name}`;
    const input = make("input", "", { id, name, type, autocomplete: "off", spellcheck: "false", value: value || "" });
    form.append(make("label", title, { for: id }), input);
    return input;
  };
  box.append(make("summary", one.title), make("p", one.help, { class: "quiet" }), form);
  const label = field("label", "Name, as DCS will show it", "", "text");
  label.required = true;
  label.maxLength = 100;
  const choice = (f) => {
    const id = `offer-${number}-f-${f.name}`;
    const select = make("select", "", { id, name: f.name });
    for (const { value, title } of f.choices) {
      const option = make("option", title, { value });
      option.defaultSelected = value === f.default; // what a reset goes back to
      select.append(option);
    }
    form.append(make("label", f.title, { for: id }), select);
    return select;
  };
  const inputs = one.fields.map((f) => [
    f.name,
    f.choices ? choice(f) : field(`f-${f.name}`, f.title, f.default, f.secret ? "password" : "text"),
  ]);
  const add = make("button", "Let DCS read it", { type: "submit" });
  form.append(add);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    act(add, async () => {
      const now = await ask("POST", "/api/resources", {
        adapter: one.adapter,
        label: label.value,
        values: Object.fromEntries(inputs.map(([name, input]) => [name, input.value])),
      });
      form.reset();
      box.open = false;
      return now;
    });
  });
  return box;
}

// act does what a button says, once, and shows how the agent then stands.
async function act(button, what) {
  button.disabled = true;
  try {
    const now = await what();
    notice("");
    show(now);
  } catch (error) {
    notice(error.away ? "The agent does not answer. Is its service running?" : error.words || words(error));
    $("notice").scrollIntoView({ block: "center" }); // the form it is about may be far below
  } finally {
    button.disabled = false;
  }
}

$("pause").addEventListener("click", () => act($("pause"), () => ask("PUT", "/api/paused", { paused: !paused })));

$("pair").addEventListener("submit", (event) => {
  event.preventDefault();
  act(event.submitter || $("pair").querySelector("button"), async () => {
    const now = await ask("POST", "/api/pair", { code: $("code").value });
    $("code").value = "";
    return now;
  });
});

$("way").addEventListener("change", () => {
  proxyTouched = true;
  $("proxy-address").hidden = $("way").value !== "proxy";
});
$("address").addEventListener("input", () => { proxyTouched = true; });
$("proxy").addEventListener("submit", (event) => {
  event.preventDefault();
  act(event.submitter || $("proxy").querySelector("button"), async () => {
    const own = $("way").value === "proxy";
    if (own && !$("address").value.trim()) throw Object.assign(new Error(), { word: "proxy_not_valid" });
    const now = await ask("PUT", "/api/proxy", { choice: own ? $("address").value : $("way").value });
    proxyTouched = false;
    return now;
  });
});

async function log() {
  const box = $("log");
  const end = box.scrollTop + box.clientHeight >= box.scrollHeight - 4;
  const text = await ask("GET", "/api/log");
  if (text !== box.textContent) box.textContent = text;
  if (end) box.scrollTop = box.scrollHeight;
}

$("show-log").addEventListener("click", async () => {
  const open = $("log").hidden;
  $("log").hidden = !open;
  $("show-log").setAttribute("aria-expanded", String(open));
  $("show-log").textContent = open ? "Hide the log" : "Show the log";
  if (open) await log().catch(() => {});
});

let lost = false;
async function look() {
  try {
    show(await ask("GET", "/api/status"));
    if (!$("log").hidden) await log();
    if (lost) notice("");
    lost = false;
  } catch (error) {
    lost = true;
    notice(error.away ? "The agent does not answer. Is its service running?" : words(error));
    if (error.word === "no_key") return; // it will not change by itself
  }
  setTimeout(look, 3000);
}

addEventListener("hashchange", () => location.reload());
look();
