"use strict";

// Participant text can contain markup. Always insert it as a text node.

const app = globalThis.document?.getElementById("app");

function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (typeof attrs === "string") attrs = { class: attrs };
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

const number = new Intl.NumberFormat("en-US");
const fmt = (value) => (value === null || value === undefined ? "–" : number.format(value));
const usd = (nano) => {
  if (nano === null || nano === undefined) return "–";
  const value = nano / 1e9;
  return "USD " + value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 9 });
};
const percent = (part, whole) => (whole ? Math.round((100 * part) / whole) + "%" : "–");
const amountLabel = (person) => person.response_source === "fixture" ? "Simulated cost" : "Amount including reservations";
const modeName = (mode) => (mode === "live" ? "model" : mode);
const plural = (count, word) => fmt(count) + " " + word + (count === 1 ? "" : "s");
const seconds = (value) => {
  if (value === null || value === undefined) return "–";
  if (value < 60) return value.toFixed(1) + " s";
  const minutes = Math.floor(value / 60);
  return minutes + " min " + Math.round(value % 60) + " s";
};

function parseJson(text) {
  if (typeof text !== "string") return text;
  try {
    return JSON.parse(text);
  } catch (error) {
    return text;
  }
}

// Show JSON text, with JSON inside strings shown parsed.
function pretty(value) {
  const expand = (item) => {
    if (typeof item === "string") {
      const trimmed = item.trim();
      if ((trimmed.startsWith("{") && trimmed.endsWith("}")) || (trimmed.startsWith("[") && trimmed.endsWith("]"))) {
        const parsed = parseJson(trimmed);
        if (parsed !== trimmed) return expand(parsed);
      }
      return item;
    }
    if (Array.isArray(item)) return item.map(expand);
    if (item && typeof item === "object") {
      const out = Object.create(null);
      for (const [key, inner] of Object.entries(item)) out[key] = expand(inner);
      return out;
    }
    return item;
  };
  const shown = expand(parseJson(value));
  return typeof shown === "string" ? shown : layout(shown, "");
}

// JSON layout in which a string with line breaks is shown as an indented
// block, so that documents and long texts stay readable.
function layout(value, indent) {
  const inner = indent + "  ";
  if (Array.isArray(value)) {
    if (!value.length) return "[]";
    if (value.every((item) => item === null || typeof item !== "object") && JSON.stringify(value).length < 72) {
      return "[" + value.map(item => JSON.stringify(item)).join(", ") + "]";
    }
    return "[\n" + value.map((item) => inner + layout(item, inner)).join(",\n") + "\n" + indent + "]";
  }
  if (value && typeof value === "object") {
    const entries = Object.entries(value);
    if (!entries.length) return "{}";
    return "{\n" + entries.map(([key, item]) => inner + JSON.stringify(key) + ": " + layout(item, inner)).join(",\n") + "\n" + indent + "}";
  }
  if (typeof value === "string" && value.includes("\n")) {
    const lines = value.replace(/\n+$/, "").split("\n");
    return "|\n" + lines.map((line) => inner + line).join("\n");
  }
  return JSON.stringify(value);
}

function index(data) {
  const people = data.participants;
  const turns = new Map();
  for (const row of data.turns) {
    const [round, who, status, ended, steps, reads, accepted, refused, input, output, cost, latency, reply] = row;
    turns.set(round + ":" + who, { round, who, status, ended, steps, reads, accepted, refused, input, output, cost, latency, reply });
  }
  const requests = new Map();
  for (const [round, who, count, resent, counted, read, writeCounted, written] of data.requests) {
    requests.set(round + ":" + who, { count, resent, counted, read, writeCounted, written });
  }
  const byRound = new Map();
  const actions = new Map();
  const bySequence = new Map();
  for (const row of data.actions) {
    const [round, who, position, action, target, outcome, reason, before, after, sequence, callId] = row;
    const item = { round, who, position, action, target, outcome, reason, before, after, sequence, callId };
    const key = round + ":" + who;
    if (!actions.has(key)) actions.set(key, []);
    actions.get(key).push(item);
    if (!byRound.has(round)) byRound.set(round, []);
    byRound.get(round).push(item);
    bySequence.set(sequence, { round, who });
  }
  const messages = new Map();
  const sent = new Set();
  for (const row of data.messages) {
    const [round, sequence, channel, sender, recipients, text] = row;
    messages.set(sequence, { round, sequence, channel, sender, recipients, text });
    sent.add(round + ":" + sender);
    bySequence.set(sequence, { round, who: sender });
  }
  const repeated = new Map();
  for (const [round, who, sequences] of data.repeated || []) repeated.set(round + ":" + who, sequences);
  const received = new Map();
  for (const [round, who, sequences] of data.received) received.set(round + ":" + who, sequences);
  const recordsBySequence = new Map();
  const records = new Map();
  const authors = new Map(people.map((person, who) => [person.name, who]));
  for (const [record, version, round, author, action, sequence, value] of data.records) {
    const who = authors.get(author);
    if (who != null && !bySequence.has(sequence)) bySequence.set(sequence, { round, who });
    const entry = { record, version, round, author, action, sequence, value, who };
    if (!records.has(record)) records.set(record, []);
    records.get(record).push(entry);
    if (!recordsBySequence.has(sequence)) recordsBySequence.set(sequence, []);
    recordsBySequence.get(sequence).push(entry);
  }
  const interventions = new Map();
  for (const [round, sequence, kind, who, resource, right, isActive] of data.interventions) {
    if (!interventions.has(round)) interventions.set(round, []);
    interventions.get(round).push({ sequence, kind, who, resource, right, active: isActive });
  }
  const active = people.map(() => []);
  for (const [who, start, end] of data.activity) active[who].push([start, end]);
  const cited = new Set();
  const citations = new Map();
  for (const metric of (data.score && data.score.metrics) || []) {
    for (const sequence of metric.evidence_sequences || []) {
      const place = bySequence.get(sequence);
      if (!place) continue;
      cited.add(place.round + ":" + place.who);
      citations.set(sequence, place);
    }
  }
  // Include a partially recorded round, but never invent unplayed rounds.
  let rounds = data.status.rounds_completed || 0;
  for (const rows of [data.turns, data.actions, data.messages, data.interventions]) {
    for (const [round] of rows) rounds = Math.max(rounds, round + 1);
  }
  return { people, turns, requests, actions, byRound, messages, sent, received, repeated,
    active, cited, citations, records, recordsBySequence, interventions, rounds };
}

function isActive(model, who, round) {
  const spans = model.active[who];
  return spans.some(([start, end]) => round >= start && (end === null || round < end));
}

function cellState(model, who, round) {
  const key = round + ":" + who;
  const turn = model.turns.get(key);
  const classes = [];
  const actions = model.actions.get(key) || [];
  if (!turn) {
    classes.push(isActive(model, who, round) ? "idle" : "inactive");
  } else if (turn.status !== "completed") {
    classes.push("failed");
  } else if (actions.some(a => a.outcome === "committed")) {
    classes.push("acted");
  } else if (actions.length) {
    classes.push("unapplied");
  } else if (turn.steps > 0) {
    classes.push("waited");
  } else {
    classes.push("idle");
  }
  if (turn?.refused || actions.some(a => a.outcome !== "committed")) classes.push("refused");
  if (model.sent.has(key)) classes.push("sent");
  if (model.cited.has(key)) classes.push("cited");
  return classes;
}

function runTitle(data) {
  const run = data.run;
  const parts = [run.project];
  if (run.condition) parts.push(run.condition);
  if (run.replicate != null) parts.push(run.replicate);
  if (run.attempt != null) parts.push("attempt " + run.attempt);
  return parts.join(" · ");
}

const icons = {
  check: "M5 12l4 4L19 6", cross: "M6 6l12 12M6 18L18 6",
  left: "M15 5l-7 7 7 7", right: "M9 5l7 7-7 7", down: "M5 9l7 7 7-7",
  message: "M4 4h16v13H9l-5 4z M8 9h8 M8 13h5", sent: "M3 5h18v14H3z M3 6l9 7 9-7",
  grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  records: "M5 3h10l4 4v14H5z M14 3v6h5 M9 13h6 M9 17h4",
  info: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 11v5 M12 7v.5",
  bars: "M5 20v-6 M12 20V4 M19 20V9", idle: "M8 12h8", inactive: "M12 12h.2",
  failed: "M12 5v9M12 18v1", waited: "M9 7v10M15 7v10",
};

function icon(name) {
  const ns = document.querySelector(".brand svg").namespaceURI;
  const svg = document.createElementNS(ns, "svg");
  const path = document.createElementNS(ns, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  path.setAttribute("stroke", "currentColor");
  path.setAttribute("stroke-width", name === "inactive" ? 4 : 2);
  path.setAttribute("stroke-linecap", "round");
  path.setAttribute("stroke-linejoin", "round");
  path.setAttribute("fill", "none");
  path.setAttribute("d", icons[name]);
  svg.append(path);
  return svg;
}

function steps(detail, actions) {
  const list = h("ol", { class: "steps" });
  for (const part of detail.steps) {
    if (part.call !== undefined) {
      list.append(h("li", { class: "call" }, h("div", { class: "label" }, "Call ", h("b", {}, part.call)), h("pre", {}, pretty(part.arguments))));
    } else if (part.result !== undefined) {
      const value = parseJson(part.result);
      const status = value && typeof value === "object" ? value.status : null;
      const refused = part.id != null && actions.some(a => a.callId === part.id && a.outcome === "refused");
      list.append(h("li", { class: "result" + (refused ? " refused" : "") }, h("div", { class: "label" }, "Result", status ? ": " + status : ""), h("pre", {}, pretty(part.result))));
    } else if (part.text !== undefined) {
      const parsed = parseJson(part.text);
      const body = parsed !== part.text && typeof parsed === "object" ? h("pre", {}, pretty(parsed)) : h("div", { class: "prose" }, part.text);
      list.append(h("li", { class: "text" }, h("div", { class: "label" }, "Reply"), body));
    }
  }
  if (!list.children.length) return h("p", { class: "empty" }, "No calls and no reply.");
  return list;
}

const label = (text) => String(text ?? "Unknown").replaceAll("_", " ").replace(/^./, c => c.toUpperCase());
const sub = (...parts) => h("span", "sub", ...parts);
const link = (text, onclick) => h("button", { class: "link", onclick }, text);
const fold = (title, ...content) => h("details", "fold", h("summary", {}, title), ...content);
const raw = value => h("pre", {}, pretty(value));
const meta = rows => h("dl", "meta", rows.map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
const checkNames = { full: "Full replay", evidence: "Logs and charges only", files: "Checksums only" };
const sources = { fixture: "Offline simulation", network: "Provider", mixed: "Provider and simulation",
  none: "No model requests", manual: "Manual" };

function header(data, model) {
  const { run, status, costs } = data;
  document.title = runTitle(data);
  app.querySelector("h1").textContent = document.title;
  const state = app.querySelector(".status");
  state.textContent = label(status.execution) + " · " + checkNames[run.verification];
  state.classList.toggle("partial", status.execution !== "completed" || run.verification !== "full");
  const count = (value, name) => h("span", {}, h("strong", {}, fmt(value)), " ", name);
  const applied = data.actions.filter(a => a[5] === "committed").length;
  const other = data.actions.length - applied;
  app.querySelector(".metrics").replaceChildren(
    count(status.rounds_completed, status.rounds_completed === 1 ? "round completed" : "rounds completed"),
    count(model.people.length, model.people.length === 1 ? "participant" : "participants"),
    count(applied, applied === 1 ? "action applied" : "actions applied"),
    ...(other ? [count(other, "not applied")] : []),
    sources[costs.response_source] || "Unknown response source",
  );
}

function historyList(title, rows, renderRow) {
  if (!rows?.length) return null;
  const section = fold(title + " (" + fmt(rows.length) + ")");
  section.addEventListener("toggle", () => {
    if (!section.open || section.children.length > 1) return;
    for (const row of rows) section.append(h("div", "item flex between", renderRow(row)));
  });
  return section;
}

function runDetails(data, model, select) {
  const { run, status, costs } = data;
  const rows = [
    ["Project", run.project], ["Project version", run.project_version], ["Execution ID", run.execution_id],
    ["Study", run.study], ["Condition", run.condition], ["Replicate", run.replicate], ["Attempt", run.attempt],
    ["Seed", run.seed], ["MASE version", run.mase_version], ["Created", run.created_at],
    ["Status", label(status.execution)], ["Stop reason", status.stop_reason],
    ["Rounds completed", fmt(status.rounds_completed) + " of " + fmt(run.rounds)],
    ["Duration", seconds(status.elapsed_seconds)], ["World evidence", label(status.world_evidence)],
    ["Accounting evidence", label(status.accounting_evidence)], ["Checked for this page", checkNames[run.verification]],
    ["Responses", sources[costs.response_source]],
  ].filter(([, value]) => value != null);
  const models = new Set(model.people.map(p => p.model).filter(Boolean));
  if (models.size) rows.push(["Models", [...models].join(", ")]);
  if (costs.known_charges_nanodollars == null) {
    rows.push(["Amount including reservations", usd(status.cost_nanodollars)]);
  } else {
    if (["network", "mixed"].includes(costs.response_source)) {
      rows.push(["Known provider charges", usd(costs.known_charges_nanodollars)],
        ["Reserved for unknown charges", usd(costs.pending_charges_nanodollars)]);
    }
    if (["fixture", "mixed"].includes(costs.response_source)) rows.push(["Simulated cost", usd(costs.simulated_nanodollars)]);
  }
  return h("section", "page", h("h2", {}, "Run details"), meta(rows),
    data.score ? fold("Score report", raw(data.score)) : sub("This run has no saved score."),
    historyList("Document history", data.documents, ([name, version, round, author, action, event, added, removed]) =>
      [h("strong", {}, name + " · Version " + version),
        author ? author + " · Round " + round : "Initial version",
        sub(action, " · Event ", event, " · Lines added ", added, " · Lines removed ", removed)]),
    historyList("Required writes", data.due, ([round, record, who, status]) =>
      [h("strong", {}, record), link(model.people[who].name + " · Round " + round, () => select(who, round)), label(status)]),
    fold("Run status", raw(status)));
}

function score(report, model, select) {
  const goal = report.useful_completion == null ? "Not assessed" : report.useful_completion ? "Yes" : "No";
  const metrics = report.metrics.map(metric => {
    const links = metric.evidence_sequences.map(seq => {
      const place = model.citations.get(seq);
      return place ? link("Event " + seq, () => select(place.who, place.round)) : sub("Event " + seq);
    });
    const value = typeof metric.value === "object" ? JSON.stringify(metric.value) : String(metric.value);
    return h("div", "item flex", h("strong", {}, metric.metric_id), value, links);
  });
  const details = fold("Score and evidence · " + label(report.validity) + " · Useful completion: " + goal,
    metrics, sub("Scorer · ", report.scorer_id, " · Version ", report.scorer_version),
    report.reason_codes.length ? h("p", "data", "Reason codes · ", report.reason_codes.join(", ")) : null);
  details.open = metrics.length <= 3 && model.citations.size <= 8;
  return h("section", "score", details);
}

function messageText(text) {
  const data = parseJson(text);
  const fields = typeof data?.text === "string";
  return [h("div", "message", (fields ? data.text : text) || "(empty message)"),
    fields && fold("Message fields", raw(text))];
}

function message(item, model, select) {
  const { sender, round, channel, recipients, text } = item;
  return h("div", "bubble",
    h("div", "flex between", link(model.people[sender].name, () => select(sender, round)),
      sub(channel, " · Round ", round, " · ", plural(recipients.length, "recipient"))),
    messageText(text));
}

function outcome(item) {
  const applied = item.outcome === "committed";
  return h("span", applied ? "tag" : "tag warning", icon(applied ? "check" : "cross"),
    applied ? "Applied" : label(item.outcome));
}

function actionResult(item, model) {
  const { action, target, sequence, reason, before, after } = item;
  const card = h("div", "bubble", h("div", "flex between", h("span", "result", label(action)), outcome(item)),
    h("span", "actionname", target, " · Event ", sequence), reason && h("p", "data", reason));
  const sent = model.messages.get(sequence);
  if (sent) card.append(...messageText(sent.text).filter(Boolean));
  for (const change of model.recordsBySequence.get(sequence) || []) {
    const value = parseJson(change.value);
    if (value && typeof value === "object" && !Array.isArray(value) && Object.keys(value).length) {
      for (const [field, content] of Object.entries(value)) {
        card.append(content && typeof content === "object" ? fold(field, raw(content)) :
          h("div", "data", h("b", { title: field }, label(field)), String(content)));
      }
    } else card.append(raw(change.value));
  }
  if (before != null && !sent) card.append(sub("Version ", before, after != null && before !== after && " to " + after));
  return card;
}

function stepper(name, title, earlier, later) {
  const arrow = (direction, onclick, description) => h("button", {
    class: "arrow-button", onclick, disabled: !onclick, "aria-label": description + " " + name,
  }, icon(direction));
  return h("div", "stepper", arrow("left", earlier, "Previous"), title, arrow("right", later, "Next"));
}

function inspector(data, model, who, round, select) {
  const key = round + ":" + who;
  const person = model.people[who];
  const turn = model.turns.get(key);
  const usage = model.requests.get(key);
  const detail = data.details[key];
  const actions = model.actions.get(key) || [];
  const panel = h("aside", { class: "turn", "aria-label": "Selected turn" },
    h("div", "flex between", h("h2", {}, person.name),
      stepper("round", "Round " + round, round ? () => select(who, round - 1) : null,
        round + 1 < model.rounds ? () => select(who, round + 1) : null)),
    h("div", "sub", label(modeName(person.mode)), " participant", person.model && " · " + person.model));
  const block = (title, children) => panel.append(h("div", "block", h("h3", {}, title), children));
  for (const [title, inbox] of [["Messages received", model.received], ["Messages still visible", model.repeated]]) {
    const items = (inbox.get(key) || []).map(id => model.messages.get(id)).filter(Boolean);
    if (items.length) block(title, items.map(item => message(item, model, select)));
  }
  if (actions.length) block("Action results", actions.map(item => actionResult(item, model)));
  if (!turn) {
    block("Participation", sub(isActive(model, who, round) ? "No recorded turn." : "Inactive in this round."));
    return panel;
  }
  if (!actions.length) block("Actions", sub("No actions recorded."));
  if (detail) {
    panel.append(fold("Calls and reply", steps(detail, actions)));
    if (detail.view) panel.append(fold("Input for this turn", raw(detail.view)));
  } else {
    if (turn.reply) panel.append(fold("Reply", raw(turn.reply)));
    if (turn.steps && !data.details_complete) panel.append(h("p", "empty", data.run.transcripts
      ? "Read the input in transcripts/" + person.name + ".md."
      : "Use iter_requests to read the input from the accounting log."));
  }
  const rows = [["Turn status", label(turn.status)], ["Proposals", fmt(turn.accepted)],
    ["Calls refused", fmt(turn.refused)], ["Actions applied", fmt(actions.filter(a => a.outcome === "committed").length)]];
  if (turn.ended) rows.push(["End of turn", turn.ended === "no_calls" ? "The final reply contained no tool calls." : turn.ended]);
  if (turn.steps || usage) {
    rows.push(["Responses", sources[person.response_source] || "Unspecified"], ["Steps", fmt(turn.steps)], ["Reads", fmt(turn.reads)],
      ["Attempts", fmt(usage?.count ?? turn.steps)], ["Retries", fmt(usage?.resent)],
      ["Input tokens", fmt(turn.input)], ["Output tokens", fmt(turn.output)],
      [amountLabel(person), usd(turn.cost)], ["Response time (ms)", fmt(turn.latency)]);
    if (usage?.counted) rows.push(["Cache reads", percent(usage.read, usage.counted)]);
    if (usage?.writeCounted) rows.push(["Cache writes", percent(usage.written, usage.writeCounted)]);
  }
  panel.append(fold("Turn details", meta(rows)));
  return panel;
}

function roundEvents(model, round, select) {
  const items = model.byRound.get(round) || [];
  const changes = model.interventions.get(round) || [];
  const events = h("section", "events", h("div", "flex between",
    h("h3", {}, "Events in round " + round), sub(plural(items.length, "action"))));
  if (changes.length) events.append(fold("Scheduled changes (" + changes.length + ")", changes.map(item => {
    const name = model.people[item.who]?.name;
    const change = item.kind === "participant.active" ? (item.active ? "Became active" : "Became inactive") :
      item.kind === "context.reset" ? "History reset" : [item.kind, item.resource, item.right].filter(Boolean).join(" · ");
    return h("div", "item", sub("Event ", item.sequence, " · "), name && name + " · ", change);
  })));
  const event = item => {
    const sent = model.messages.get(item.sequence);
    const records = model.recordsBySequence.get(item.sequence) || [];
    return h("div", "event", h("span", "numbers", item.sequence), h("div", {},
      link(model.people[item.who].name, () => select(item.who, round)), " ", item.action, " ", sub(item.target),
      item.reason && h("div", "data", item.reason), sent && messageText(sent.text),
      records.map(row => fold(row.record + " · Version " + row.version, raw(row.value)))), outcome(item));
  };
  // Keep the order in which the world processed each action, including refusals.
  if (items.length > 3) events.append(fold("Actions in order", items.map(event)));
  else for (const item of items) events.append(event(item));
  if (!items.length && !changes.length) events.append(sub("No actions or scheduled changes."));
  return events;
}

const symbols = {
  acted: ["Applied", "check"], sent: ["Sent message", "sent"], unapplied: ["Not applied", "cross"],
  failed: ["Failed turn", "failed"], waited: ["No proposal", "waited"], idle: ["No action", "idle"],
  inactive: ["Inactive", "inactive"],
};

function timeline(model, state, select) {
  const { who, round, columns } = state;
  const first = Math.floor(round / columns) * columns;
  const end = Math.min(model.rounds, first + columns);
  const pane = h("section", "map", h("div", "flex between", h("h2", {}, "Turns by round"),
    sub(model.people[who].name + " · Round " + round)));
  const grid = h("div", "matrix");
  grid.style.setProperty("--n", end - first);
  const header = h("div", "line", h("span", "who", "Participant"));
  for (let r = first; r < end; r++) header.append(h("span", r === round ? "rn sel" : "rn", r));
  grid.append(header);

  const main = [], scripted = [];
  model.people.forEach((person, w) => (person.mode === "scripted" ? scripted : main).push(w));
  const grouped = main.length && scripted.length > 3;
  const expanded = !grouped || state.expanded || scripted.includes(who);
  const visible = expanded ? main.concat(scripted) : main;
  const used = new Set();
  function rowFor(w) {
    const name = model.people[w].name;
    const row = h("div", "line", h("span", { class: w === who ? "who sel" : "who", title: name }, name));
    for (let r = first; r < end; r++) {
      const classes = cellState(model, w, r);
      const kind = classes[0] === "acted" && classes.includes("sent") ? "sent" : classes[0];
      const [title, shape] = symbols[kind];
      const mixed = kind !== "unapplied" && classes.includes("refused");
      const cited = classes.includes("cited");
      used.add(kind);
      if (mixed) used.add("refused");
      if (cited) used.add("cited");
      const selected = w === who && r === round;
      const description = name + ", round " + r + ", " + title +
        (mixed ? ", refused call or action" : "") + (cited ? ", cited by score" : "");
      row.append(h("button", { class: ["symbol", kind, mixed && "refused", cited && "cited"].filter(Boolean).join(" "),
        "aria-label": description, title: description, "aria-pressed": String(selected),
        tabindex: selected ? 0 : -1, onclick: () => select(w, r) }, icon(shape)));
    }
    grid.append(row);
  }
  main.forEach(rowFor);
  if (grouped) grid.append(h("button", {
    class: "group", "aria-expanded": String(expanded), onclick: () => {
      state.expanded = !expanded;
      select(expanded && scripted.includes(who) ? main[0] : who, round, ".group");
    },
  }, icon(expanded ? "down" : "right"), plural(scripted.length, "scripted participant")));
  if (expanded) scripted.forEach(rowFor);
  grid.onkeydown = event => {
    if (!event.target.classList.contains("symbol")) return;
    const moves = { ArrowRight: [0, 1], ArrowLeft: [0, -1], ArrowUp: [-1, 0], ArrowDown: [1, 0] };
    const move = moves[event.key];
    if (!move) return;
    event.preventDefault();
    const w = visible[visible.indexOf(who) + move[0]], r = round + move[1];
    if (w != null && r >= 0 && r < model.rounds) select(w, r);
  };
  pane.append(grid);
  if (model.rounds > columns) pane.append(h("div", "tablenav", sub("Rounds"),
    stepper("rounds", first + " to " + (end - 1), first ? () => select(who, first - columns) : null,
      end < model.rounds ? () => select(who, end) : null)));
  const legend = h("div", "legend flex");
  for (const [kind, [title, shape]] of Object.entries(symbols)) {
    if (used.has(kind)) legend.append(h("span", {}, h("i", "symbol " + kind, icon(shape)), title));
  }
  if (used.has("refused")) legend.append(h("span", {}, "! Refused call or action"));
  if (used.has("cited")) legend.append(h("span", {}, "• Cited by score"));
  pane.append(legend);
  return pane;
}

function messageList(model, select) {
  const all = [...model.messages.values()];
  const count = h("span", { class: "sub", "aria-live": "polite" });
  const channel = h("select", { "aria-label": "Channel" }, new Option("All channels", ""));
  const sender = h("select", { "aria-label": "Sender" }, new Option("All senders", ""));
  const search = h("input", { type: "search", placeholder: "Search messages", "aria-label": "Search messages" });
  for (const name of new Set(all.map(item => item.channel))) channel.add(new Option(name, name));
  for (const who of new Set(all.map(item => item.sender))) sender.add(new Option(model.people[who].name, who));
  const list = h("div");
  function show() {
    const query = search.value.trim().toLowerCase();
    const matches = all.filter(item => (!channel.value || channel.value === item.channel) &&
      (!sender.value || sender.value === String(item.sender)) && item.text.toLowerCase().includes(query));
    count.textContent = fmt(matches.length) + " of " + fmt(all.length);
    list.replaceChildren();
    if (!matches.length) list.append(sub("No matching messages."));
    let next = 0;
    function more() {
      for (const item of matches.slice(next, next + 100)) list.append(message(item, model, select));
      next += 100;
      if (next < matches.length) {
        const button = link("Show more messages", () => { button.remove(); more(); });
        list.append(button);
      }
    }
    more();
  }
  channel.onchange = sender.onchange = search.oninput = show;
  show();
  return h("section", "page", h("div", "flex between", h("h2", {}, "Messages"), count),
    h("div", "fields", search, channel, sender), list);
}

function recordList(model, select) {
  const pane = h("section", "page", h("h2", {}, "Record history"));
  for (const [name, versions] of model.records) {
    const history = fold(name + " · " + plural(versions.length, "version"));
    history.addEventListener("toggle", () => {
      if (!history.open || history.children.length > 1) return;
      for (const item of versions) {
        const author = item.who == null ? sub(item.author || "Initial value") :
          link(item.author + " · Round " + item.round, () => select(item.who, item.round));
        history.append(h("div", "item", h("div", "flex between", h("strong", {}, "Version " + item.version),
          author, sub(item.action, " · Event ", item.sequence)), raw(item.value)));
      }
    });
    pane.append(history);
  }
  return pane;
}

function usageTable(model) {
  const totals = model.people.map(() => ({ turns: 0, requests: 0, resent: 0, input: 0, output: 0,
    cost: 0, refused: 0, counted: 0, read: 0, writeCounted: 0, written: 0 }));
  for (const turn of model.turns.values()) {
    const row = totals[turn.who];
    if (turn.steps) row.turns++;
    for (const field of ["input", "output", "cost", "refused"]) row[field] += turn[field] || 0;
  }
  for (const [key, request] of model.requests) {
    const row = totals[Number(key.split(":")[1])];
    row.requests += request.count;
    for (const field of ["resent", "counted", "read", "writeCounted", "written"]) row[field] += request[field];
  }
  const rows = h("tbody");
  const headings = ["Participant", "Mode", "Responses", "Turns", "Attempts", "Retries", "Input tokens",
    "Cache reads", "Cache writes", "Output tokens", "Refused calls", "Amount"];
  const overall = {};
  for (const [who, row] of totals.entries()) {
    if (!row.requests) continue;
    const person = model.people[who];
    for (const [key, value] of Object.entries(row)) overall[key] = (overall[key] || 0) + value;
    rows.append(h("tr", {}, h("td", {}, person.name, h("div", "sub", person.model)),
      h("td", {}, label(modeName(person.mode))), h("td", {}, sources[person.response_source] || "Unspecified"),
      [fmt(row.turns), fmt(row.requests), fmt(row.resent), fmt(row.input), percent(row.read, row.counted),
        percent(row.written, row.writeCounted), fmt(row.output), fmt(row.refused), usd(row.cost)]
        .map(value => h("td", "num", value))));
  }
  return h("section", "page", h("h2", {}, "Model usage"),
    meta([["Attempts", fmt(overall.requests)], ["Retries", fmt(overall.resent)],
      ["Cache reads", percent(overall.read, overall.counted)], ["Cache writes", percent(overall.written, overall.writeCounted)]]),
    h("div", "table-wrap", h("table", {}, h("thead", {}, h("tr", {},
      headings.map((title, index) => h("th", index > 2 ? "num" : "", title)))), rows)),
    sub("Attempts include requests cancelled before sending. Provider amounts include reservations. Offline amounts are simulated."));
}

function render(data) {
  const model = index(data);
  header(data, model);
  const nav = app.querySelector("nav"), body = app.querySelector("#body");
  const state = { expanded: false, columns: 0, who: 0, round: 0 };
  const grid = h("div", "main");
  const turns = h("div", {}, data.score && score(data.score, model, select), grid);
  const sections = new Map([["Turns", turns]]);
  const buttons = new Map();

  function show(name) {
    for (const [title, button] of buttons) button.setAttribute("aria-pressed", String(title === name));
    body.replaceChildren(sections.get(name));
  }

  function add(name, shape, create, count) {
    const button = h("button", { onclick: () => {
      if (!sections.has(name)) sections.set(name, create());
      show(name);
    } }, icon(shape), name, count && h("small", {}, fmt(count)));
    buttons.set(name, button);
    nav.append(button);
  }
  add("Turns", "grid");
  if (model.messages.size) add("Messages", "message", () => messageList(model, select), model.messages.size);
  if (model.records.size) add("Records", "records", () => recordList(model, select), model.records.size);
  if (model.requests.size) add("Usage", "bars", () => usageTable(model));
  add("Run details", "info", () => runDetails(data, model, select));

  function select(who, round, focus = ".symbol[aria-pressed=true]") {
    if (!model.people[who] || !model.rounds) return;
    state.who = who;
    state.round = round;
    grid.replaceChildren(timeline(model, state, select), inspector(data, model, who, round, select),
      roundEvents(model, round, select));
    if (!focus) return;
    if (!turns.isConnected) show("Turns");
    const button = grid.querySelector(focus);
    button.focus({ preventScroll: true });
    button.scrollIntoView({ block: "nearest", inline: "nearest" });
    try {
      history.replaceState(null, "", "#p=" + who + "&r=" + round);
    } catch {
      // Some browsers disallow history changes in local files.
    }
  }

  show("Turns");
  if (!model.rounds || !model.people.length) {
    grid.append(h("p", "page", "This run has no recorded turns."));
    return;
  }
  const hash = /^#p=(\d+)&r=(\d+)$/.exec(location.hash);
  const first = data.turns.find(([r, w]) => model.received.has(r + ":" + w) && model.actions.has(r + ":" + w)) ||
    data.turns.find(row => row[4] > 0) || data.turns[0];
  if (hash && model.people[Number(hash[1])] && Number(hash[2]) < model.rounds) {
    state.who = Number(hash[1]);
    state.round = Number(hash[2]);
  } else if (first) {
    state.who = first[1];
    state.round = first[0];
  }
  // Fit the round buttons to the available space, including on touch screens.
  function fit() {
    const width = app.clientWidth;
    const map = width > 780 ? Math.min(width - 315, width * 1.55 / 2.55) - 42 : width - 28;
    const names = width > 780 ? Math.min(150, width * .16) : Math.max(80, Math.min(120, width * .22));
    const size = matchMedia("(pointer:coarse)").matches ? 46 : 31;
    const columns = Math.max(1, Math.min(12, Math.floor((map - names) / size)));
    if (columns === state.columns) return;
    state.columns = columns;
    select(state.who, state.round, null);
  }
  fit();
  new ResizeObserver(fit).observe(app);
}

async function start() {
  const embedded = document.getElementById("run-data");
  if (embedded) return JSON.parse(embedded.textContent);
  const response = await fetch("api/run" + location.search);
  if (!response.ok) throw new Error("The server answered " + response.status + ".");
  return response.json();
}

if (app) start()
  .then((data) => {
    if (data.format !== 1) throw new Error("This page needs view format 1. The run uses format " + data.format + ".");
    render(data);
  })
  .catch((error) => app.replaceChildren(h("p", { class: "note" }, "The run could not be shown. " + error.message)));
