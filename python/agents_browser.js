// The browser half of the agents (agents_browser.py): the only code that works out the
// owner's private key and opens what the runner sealed. AGENTS-CRYPTO.md says why and how.
//
// The user key comes from this tab's sessionStorage (tab_key.js) or is typed here. It, the
// data key and the private key are never sent, stored or logged.

const TAB_KEY = "aiui_user_key";                // tab_key.js
const WRAP_INFO = "aiui user key wraps data key, v1";       // vault.INFO
const RESULTS_INFO = "aiui agent results x25519 v1";

const utf8 = (text) => new TextEncoder().encode(text);
const fromB64 = (text) => Uint8Array.from(atob(text), (c) => c.charCodeAt(0));
const toB64 = (bytes) => btoa(String.fromCharCode(...bytes));

// --- keys ------------------------------------------------------------------------

// The 16 bytes of a user key as people type it (vault.parse), or null.
export function parseKey(typed) {
  const swap = { 0: "O", 1: "I", 8: "B" };
  const text = String(typed || "").toUpperCase().replace(/[^A-Z0-9]/g, "")
    .replace(/[018]/g, (c) => swap[c]);
  if (text.length !== 26 || /[^A-Z2-7]/.test(text)) return null;
  const out = new Uint8Array(16);
  let bits = 0, have = 0, n = 0;
  for (const c of text) {
    bits = ((bits << 5) | "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(c)) & 0xffff;
    have += 5;
    if (have >= 8 && n < 16) { have -= 8; out[n++] = (bits >> have) & 0xff; }
  }
  return out;
}

async function hkdf(key, salt, info) {
  const from = await crypto.subtle.importKey("raw", key, "HKDF", false, ["deriveBits"]);
  return new Uint8Array(await crypto.subtle.deriveBits(
    { name: "HKDF", hash: "SHA-256", salt, info: utf8(info) }, from, 256));
}

// {publicKey, privateKey} of this owner. `locked` is what the server has: {owner, version,
// salt, wrapped}. Throws if the user key is not the one that wrapped the data key.
export async function keyPair(sodium, typed, locked) {
  const user = parseKey(typed);
  if (!user) throw new Error("not a key");
  const wrapped = fromB64(locked.wrapped);
  const wrapping = await hkdf(user, fromB64(locked.salt), WRAP_INFO);
  user.fill(0);
  const aes = await crypto.subtle.importKey("raw", wrapping, "AES-GCM", false, ["decrypt"]);
  wrapping.fill(0);
  const dek = new Uint8Array(await crypto.subtle.decrypt({
    name: "AES-GCM", iv: wrapped.subarray(0, 12),
    // as Python's json.dumps(["dek", owner, version]) writes it: vault.wrap
    additionalData: utf8(`["dek", ${JSON.stringify(locked.owner)}, ${locked.version}]`),
  }, aes, wrapped.subarray(12)));
  const privateKey = await hkdf(dek, utf8(locked.owner), RESULTS_INFO);
  dek.fill(0);
  return { privateKey, publicKey: sodium.crypto_scalarmult_base(privateKey) };
}

// --- opening ---------------------------------------------------------------------

// The content of a sealed box, or null: another key, changed bytes, or not from this place.
export function open(sodium, pair, place, sealed) {
  try {
    const said = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(
      sodium.crypto_box_seal_open(fromB64(sealed), pair.publicKey, pair.privateKey)));
    const right = said.v === 1 && said.kind === place.kind && said.owner === place.owner
      && said.agent === place.agent && said.id === place.id;
    return right && said.content && typeof said.content === "object" ? said.content : null;
  } catch (e) {
    return null;
  }
}

// --- hiding ------------------------------------------------------------------------

export const REASONS = ["not interested", "wrong item", "sold or gone", "too far"];
const WRONG = "wrong item", GONE = "sold or gone", SUGGEST_AT = 3;

// Why a result was hidden, for its owner alone, in base64. Of one length whatever the reason is, and if there is none, so that
// the length does not tell it.
export function sealWhy(sodium, publicKey, place, why) {
  return toB64(sodium.crypto_box_seal(utf8(JSON.stringify({
    v: 1, ...place, kind: "hide", content: { why, pad: " ".repeat(20 - why.length) } })), publicKey));
}

const printsOf = (i) => (Array.isArray(i.content.prints) ? i.content.prints.filter((p) => typeof p === "string") : []);

// All the results of the listing that this one is of, the newest first as `items` are: an earlier price is one of its own.
export function ofListing(items, one) {
  const prints = new Set(printsOf(one));
  return items.filter((i) => i.id === one.id || printsOf(i).some((p) => prints.has(p)));
}

// What the server is told to hide a listing, or to show it again. One without a price never comes back: so is what is gone.
export function moveOf(items, one, hide, why, n, seal) {
  const its = ofListing(items, one), at = its[0].content.price;
  return { n, hide, prints: [...new Set(its.flatMap(printsOf))], price: hide && why !== GONE && at > 0 ? at : null,
    results: Object.fromEntries(its.map((i) => [i.id, hide ? seal(i.id, why) : null])), why };
}

// The results as they are once the server has seen to these moves.
export function withMoves(items, moves) {
  return items.map((i) => moves.reduce((was, m) => (Object.hasOwn(m.results, i.id) ? { ...was, hidden: m.hide, why: m.hide ? m.why : "" } : was), i));
}

// The items of the plan of which 3 listings or more were hidden as the wrong item, without those the brief says "not" to.
export function suggested(items, nots) {
  const count = new Map(), seen = new Set();
  for (const i of items) {
    if (!i.hidden || i.why !== WRONG || typeof i.content.item !== "string" || !i.content.item) continue;
    const its = [i.id, ...printsOf(i)], known = its.some((p) => seen.has(p));
    its.forEach((p) => seen.add(p));
    if (!known) count.set(i.content.item, (count.get(i.content.item) || 0) + 1);
  }
  return [...count].filter(([item, n]) => n >= SUGGEST_AT && !nots.includes(`not ${item}`.toLowerCase())).map(([item]) => item);
}

// --- libsodium, from the app itself ------------------------------------------------

let loading;

// The two files are as npm has them (static/sodium). The second imports the first by its
// package name, which a browser does not know, so it is given the address.
export function loadSodium(base) {
  loading = loading || (async () => {
    const [core, wrappers] = await Promise.all(["libsodium.mjs", "libsodium-wrappers.mjs"].map(
      async (name) => {
        const got = await fetch(new URL(name, base));
        if (!got.ok) throw new Error(`${name}: HTTP ${got.status}`);
        return got.text();
      }));
    const module = (text) => URL.createObjectURL(new Blob([text], { type: "text/javascript" }));
    const { default: sodium } = await import(
      module(wrappers.replace('from"libsodium"', `from"${module(core)}"`)));
    await sodium.ready;
    return sodium;
  })();
  loading.catch(() => { loading = null; });         // a lost connection: tried again
  return loading;
}

// --- drawing: what the runner found is text from strangers, so it is only ever text ------

function el(name, cls, ...inside) {
  const e = document.createElement(name);
  if (cls) e.className = cls;
  e.append(...inside.filter((x) => x !== null && x !== undefined && x !== ""));
  return e;
}

// The address if it is one of the web, else null: never javascript: or data:.
export function webLink(link) {
  try {
    const url = new URL(String(link));
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch (e) { return null; }
}

export function money(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "no price";
  const cents = Number.isInteger(value) ? 0 : 2;
  return "$" + value.toLocaleString("en-CA", { minimumFractionDigits: cents, maximumFractionDigits: cents });
}

export const price = (c) => c.approx === true && typeof c.price === "number" ? `≈ ${money(c.price)} CAD` : money(c.price);

// Which rate a price was converted with, and of which day: {rate, date}, no date for the rate of the runner's config.
export function rateSaid(usd) {
  if (!usd || typeof usd.rate !== "number") return null;
  return `US$1 = $${usd.rate} CAD, ${usd.date ? `Bank of Canada, ${day(usd.date)}` : "the rate set in the runner's config"}`;
}

const day = (at) => String(at || "").slice(0, 10);
const plural = (n, noun) => `${n} ${noun}${n === 1 ? "" : "s"}`;
const GROUPS = [["match", "Match"], ["partial", "Partial"], ["bundle", "Bundle"]];

const priced = (i) => typeof i.content.price === "number" && Number.isFinite(i.content.price);

// Those whose price could not be read are in no group, also when an earlier version called them partial.
export const unpriced = (items) => items.filter((i) => !priced(i));

// Every result with a price under exactly one heading: a group nobody knows is shown as partial.
export function grouped(items) {
  const known = GROUPS.map(([g]) => g);
  return GROUPS.map(([g, title]) => [title, items.filter(priced).filter((i) =>
    (known.includes(i.content.group) ? i.content.group : "partial") === g)]);
}

// "Searched: RX 7600 XT 16GB (Kijiji, Shopping), RTX 3090 (Web)": which items each source was asked for. One that
// was asked again in simpler words, as it found nothing, says so: "Kijiji, Kijiji again as “RX 7600 XT”".
export function searchedLine(searched, labels) {
  const by = new Map();
  for (const s of Array.isArray(searched) ? searched : []) {
    const what = String(s.item || s.retry_of || s.query), source = String((labels && labels[s.source]) || s.source).replace(/ search$/, "");
    if (!by.has(what)) by.set(what, new Set());
    by.get(what).add(s.retry_of ? `${source} again as “${s.query}”` : source);
  }
  return by.size ? `Searched: ${[...by].map(([what, sources]) => `${what} (${[...sources].join(", ")})`).join(", ")}` : null;
}

const WENT = { seen: "seen before", hidden: "hidden by you", shop: "shop or category page", no_price: "no price", above: "above ", below: "below ",
  outside: "outside the distance or origin", seller: "from sellers left out", condition: "broken or for parts",
  not_acceptable: "not acceptable", duplicate: "found twice", later: "left for the next run" };

// (how many were kept, [what became of the others, the most first]). A reason that this page does not know is shown by its own name.
function whereTo(counts, limits) {
  const by = new Map();
  let kept = 0;
  for (const [why, n] of Object.entries(counts)) {
    if (typeof n !== "number") continue;
    if (GROUPS.some(([g]) => g === why)) { kept += n; continue; }
    const as = why.startsWith("no_price") ? "no_price" : why;
    by.set(as, (by.get(as) || 0) + n);
  }
  return [kept, [...by].sort((a, b) => b[1] - a[1]).map(([why, n]) =>
    `${n} ${Object.hasOwn(WENT, why) ? WENT[why] : why}${why === "above" || why === "below" ? money(limits[why]) : ""}`)];
}

// "84 found · 31 not acceptable · 22 above $720 · 13 no price · 1 kept": where every listing of a run went, the most
// first. The numbers add up to what was found.
export function funnelLine(funnel) {
  if (!funnel || typeof funnel !== "object" || !funnel.counts || typeof funnel.found !== "number") return null;
  const [kept, said] = whereTo(funnel.counts, funnel);
  return [`${funnel.found} found`, ...said, `${kept} kept`].join(" · ");
}

// "Shopping: Amazon CA 13: 13 above $720; Newegg.ca 12: 9 above $720, 2 not acceptable, 1 kept": the same by seller.
export function sellersLine(funnel) {
  const some = funnel && Array.isArray(funnel.sellers) ? funnel.sellers.filter((s) => s && s.counts) : [];
  if (!some.length) return null;
  return "Shopping: " + some.map((s) => {
    const [kept, said] = whereTo(s.counts, funnel);
    return `${s.seller} ${Number(s.found) || 0}: ${[...said, ...(kept ? [`${kept} kept`] : [])].join(", ")}`;
  }).join("; ");
}

const PAUSED = "Paid searches paused: Serper credits";       // as the runner notes it (deal_finder.py)

// What each run says, where its listings went first, then the failed sources; none is left out, nor a run that does not open.
export function runLines(runs, labels) {
  return runs.map(({ at, when, content }) => {
    const sources = content && Array.isArray(content.sources) ? content.sources : null;
    if (!sources) return { at, when, bad: true, parts: [{ bad: true, text: "cannot be opened" }] };
    const notes = (Array.isArray(content.notes) ? content.notes : []).map(String);
    const paused = notes.includes(PAUSED);
    const parts = sources.filter((s) => !(paused && s.ok !== true && s.error === "paused: Serper credits")).map((s) => {
      const name = String((labels && labels[s.source]) || s.source);
      return s.ok === true ? { bad: false, text: `${name}: ${Number(s.found) || 0} found` }
        : { bad: true, text: `${name}: failed${s.error ? `, ${s.error}` : ""}` };
    }).sort((a, b) => b.bad - a.bad);
    if (paused) parts.unshift({ bad: true, text: PAUSED });
    const went = funnelLine(content.funnel);
    if (went) parts.unshift({ bad: false, text: went });
    const sellers = sellersLine(content.funnel);
    if (sellers) parts.push({ bad: false, text: sellers });
    const searched = searchedLine(content.searched, labels);
    if (searched) parts.push({ bad: false, text: searched });
    // A run made before the runner said its model has no such field.
    if ("model" in content) {
      const calls = Number(content.model_calls) || 0;
      parts.push({ bad: false, text: content.model
        ? `Model: ${content.model}, ${calls} call${calls === 1 ? "" : "s"}` : "Model: none" });
    }
    const rate = rateSaid(content.usd);
    if (rate) parts.push({ bad: false, text: rate });
    for (const note of notes.filter((n) => n !== PAUSED)) {
      parts.push({ bad: false, text: note });
    }
    return { at, when, bad: parts.some((p) => p.bad), parts };
  });
}

// A time as the server wrote it in the user's time zone, [text, "EST"]: which zone that is shows on hover.
function moment(cls, before, when) {
  const [text, zone] = Array.isArray(when) ? when : ["", ""];
  return Object.assign(el("span", cls, before + text), { title: zone });
}

function button(cls, text, then) {
  const b = Object.assign(el("button", cls, text), { type: "button" });
  b.addEventListener("click", () => { b.disabled = true; then(); });
  return b;
}

// Under a result: "Hide", with the reason if one is chosen. `move(item, hide, why)` does it.
export function hideLine(item, move) {
  const why = el("select", "", Object.assign(el("option", "", "Reason (optional)"), { value: "" }),
    ...REASONS.map((r) => Object.assign(el("option", "", r[0].toUpperCase() + r.slice(1)), { value: r })));
  why.setAttribute("aria-label", "Reason for hiding, optional");
  return el("div", "aiui-hide", why, button("", "Hide", () => move(item, true, why.value || "")));
}

const unhideLine = (item, move) => el("div", "aiui-hide",
  el("span", "aiui-quiet", item.why ? `Hidden: ${item.why}` : "Hidden"), button("", "Unhide", () => move(item, false, "")));

// "Show hidden (N)", shut unless its owner opened it; `drawn(item, line)` draws one.
function hiddenBox(items, acts, drawn) {
  if (!items.length) return null;
  const box = el("details", "aiui-aside", el("summary", "", `Show hidden (${items.length})`), ...items.map((i) => drawn(i, unhideLine(i, acts.move))));
  box.open = acts.state.open === true;
  box.addEventListener("toggle", () => { acts.state.open = box.open; });
  return box;
}

function resultCard({ content: c, fresh, when }, line) {
  const href = webLink(c.link);
  const title = el(href ? "a" : "span", "aiui-find-title", String(c.title || "Without a title"));
  if (href) Object.assign(title, { href, target: "_blank", rel: "noopener noreferrer" });
  const cost = el("b", "", price(c)), rate = c.approx === true ? rateSaid(c.usd_rate) : null;
  if (rate) cost.title = rate;
  const marks = el("div", "aiui-chips");
  if (typeof c.dropped_from === "number") {
    marks.append(el("span", "aiui-chip aiui-drop", `price dropped from ${money(c.dropped_from)}`));
  }
  if (c.first_seen) marks.append(moment("aiui-chip aiui-found", "first seen ", when));
  marks.append(el("span", "aiui-chip aiui-found", String(c.source || "unknown source")));
  const reasons = Array.isArray(c.reasons) ? c.reasons : [];
  return el("div", "aiui-find" + (fresh ? " aiui-fresh" : ""),
    el("div", "aiui-find-head", title, cost), marks,
    reasons.length ? el("ul", "", ...reasons.map((r) => el("li", "", String(r)))) : null,
    typeof c.caveat === "string" && c.caveat ? el("p", "aiui-caveat", `Note: ${c.caveat}`) : null, line);
}

function runList(lines) {
  const line = (run) => el("div", "aiui-run", moment("", "", run.when),
    ...run.parts.map((p) => el("span", p.bad ? "aiui-bad" : "", p.text)));
  if (!lines.length) return el("p", "aiui-quiet", "This agent has not searched yet.");
  const older = lines.slice(1);
  if (!older.length) return line(lines[0]);
  const failed = older.filter((r) => r.bad).length;
  return el("div", "", line(lines[0]), el("details", "", el("summary", "", plural(older.length, "earlier run")
    + (failed ? `, ${failed} with a failed source` : "")), ...older.map(line)));
}

// `acts`: {move(item, hide, why), exclude(item of the plan), state}, what its owner does there and what is open.
export function view(items, runs, data, shut, acts) {
  const box = el("div", "aiui-finds");
  for (const item of Array.isArray(data.nots) ? suggested(items, data.nots) : []) {
    box.append(el("div", "aiui-find aiui-suggest", el("p", "", `Add: not ${item}?`), el("p", "aiui-quiet",
      `You hid ${SUGGEST_AT} or more of these as the wrong item. This adds the line to the brief, and the next run makes a new plan.`),
    button("aiui-open", "Add to the brief", () => acts.exclude(item))));
  }
  box.append(el("h4", "", "Last search"), runList(runLines(runs, data.sources)));
  const shown = items.filter((i) => !i.hidden), card = (i) => resultCard(i, hideLine(i, acts.move));
  for (const [title, some] of grouped(shown)) {
    box.append(el("h4", "", `${title} · ${some.length}`),
      ...(some.length ? some.map(card) : [el("p", "aiui-quiet", "Nothing yet.")]));
  }
  const aside = unpriced(shown);
  if (aside.length) {
    box.append(el("details", "aiui-aside", el("summary", "", `Couldn't check the price (${aside.length})`), ...aside.map(card)));
  }
  const hidden = hiddenBox(items.filter((i) => i.hidden), acts, resultCard);
  if (hidden) box.append(hidden);
  if (shut) box.append(el("p", "aiui-bad", `${plural(shut, "result")} cannot be opened: changed, or sealed for another key.`));
  return box;
}

function askKey(wrong, then) {
  const input = Object.assign(document.createElement("input"),
    { type: "password", autocomplete: "off" });
  input.setAttribute("aria-label", "Encryption key");
  const form = el("form", "aiui-finds", el("p", "", wrong ? "That key does not open your results."
    : "This tab does not have your key. Give it to open the results: it stays in this page and is not sent."),
  input, el("button", "aiui-open", "Open"));
  form.addEventListener("submit", (event) => { event.preventDefault(); then(input.value); });
  return form;
}

// --- Streamlit ---------------------------------------------------------------------------

const views = new WeakMap();        // parentElement -> {typed, fresh, turn, moves (hides that the server has not seen to), state}
const wait = (ms) => new Promise((done) => { setTimeout(done, ms); });

// The user key that tab_key.js keeps, once it is there: it may be put there in this very run.
async function fromTab(tries) {
  for (let n = 0; ; n++) {
    let key = null;
    try { key = window.sessionStorage.getItem(TAB_KEY); } catch (e) { return null; }
    if (key || n >= tries) return key;
    await wait(250);
  }
}

const sodiumHere = () => loadSodium(new URL("/app/static/sodium/", window.location.origin));

async function sayPublic(data, alive, send) {
  const typed = await fromTab(60);
  if (!typed || !alive()) return;
  const pair = await keyPair(await sodiumHere(), typed, data.locked);
  pair.privateKey.fill(0);
  if (alive()) send("public", toB64(pair.publicKey));
}

async function drawResults(data, me, alive, put, send) {
  const typed = me.typed || await fromTab(4);
  const again = (key) => { me.typed = key; me.asked = true; drawResults(data, me, alive, put, send).catch(me.failed); };
  if (!alive()) return;
  if (!typed) { put(askKey(false, again)); return; }
  const sodium = await sodiumHere();
  let pair;
  try {
    pair = await keyPair(sodium, typed, data.locked);
  } catch (e) {
    me.typed = null;
    if (alive()) put(askKey(true, again));
    return;
  }
  const at = (kind, id) => ({ kind, owner: data.locked.owner, agent: data.agent, id });
  const opened = data.results.map((r) => ({ ...r, content: open(sodium, pair, at("result", r.id), r.sealed),
    why: r.hidden && r.why ? String((open(sodium, pair, at("hide", r.id), r.why) || {}).why || "") : "" }));
  const runs = data.runs.map((r) => ({ at: r.at, when: r.when, content: open(sodium, pair, at("run", r.id), r.sealed) }));
  pair.privateKey.fill(0);
  if (!alive()) return;
  const good = opened.filter((r) => r.content);
  const unread = good.filter((r) => r.unread && !r.hidden && !me.fresh.has(r.id)).map((r) => r.id);
  unread.forEach((id) => me.fresh.add(id));         // stays marked until the view is closed
  const shut = opened.length - good.length;
  me.moves = me.moves.filter((m) => m.n > data.handled);        // of the others the server's word holds, also if it failed
  const now = () => withMoves(good.map((r) => ({ id: r.id, content: r.content, when: r.when, hidden: r.hidden, why: r.why, fresh: me.fresh.has(r.id) })), me.moves);
  const acts = { state: me.state, exclude: (item) => send("exclude", { item, n: Date.now() }), move: (item, hide, why) => {
    const n = Math.max(Date.now(), data.handled + 1, ...me.moves.map((m) => m.n + 1));
    me.moves.push(moveOf(now(), item, hide, why, n, (id, w) => sealWhy(sodium, pair.publicKey, at("hide", id), w)));
    if (alive()) draw();                                        // at once, before the server has answered
    send("hide", me.moves.map(({ why: _, ...m }) => m));        // the reason goes sealed only
  } };
  const draw = () => put(data.kind === "grocery_planner" ? weekView(now(), runs, data, shut, (swap) => send("swap", swap), acts)    // grocery_browser.js
    : view(now(), runs, data, shut, acts));
  draw();
  if (me.asked) { me.asked = false; send("public", toB64(pair.publicKey)); }
  if (unread.length) send("read", unread);
}

export default function ({ data, parentElement, setTriggerValue }) {
  let me = views.get(parentElement);
  if (!me) views.set(parentElement, me = { fresh: new Set(), turn: 0, moves: [], state: {} });
  const turn = ++me.turn;
  const alive = () => me.turn === turn && parentElement.isConnected;
  const put = (node) => {
    const old = parentElement.querySelector(".aiui-finds");
    if (old) old.replaceWith(node); else parentElement.append(node);
  };
  me.failed = (e) => {
    if (alive()) put(el("p", "aiui-finds aiui-bad", `The results could not be opened here: ${e.message || e}`));
  };
  // from Home: the card may be under those of the other agents
  if (data.goto) parentElement.closest('[class*="st-key-aiui_card_agent_"]')?.scrollIntoView({ block: "start" });
  if (data.headline) drawHeadline(data, alive, put).catch((e) => console.warn("aiui agents:", e.name));      // on Home
  else if (data.results) drawResults(data, me, alive, put, setTriggerValue).catch(me.failed);
  // Without it nothing can be sealed, and "New agent" says so.
  else sayPublic(data, alive, setTriggerValue).catch((e) => console.warn("aiui agents:", e.name));
  return () => {                    // locked, closed, or another page: nothing stays
    me.turn++;
    me.typed = null;
    me.fresh.clear();
    parentElement.querySelector(".aiui-finds")?.remove();
  };
}
