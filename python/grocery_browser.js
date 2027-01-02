// What a grocery planner's week and its line on Home look like, once agents_browser.js has opened them: agents_browser.py puts
// this file after that one, whose el(), money(), moment() and runList() it uses. What is in a week: runner/grocery.py.

const cost = (n) => (typeof n === "number" && Number.isFinite(n)
  ? `$${n.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : "no price");
const list = (some) => (Array.isArray(some) ? some : []);

// "best: Super C + Maxi $184 of $220", and what is not good about it.
export function bestLine(head) {
  if (!head || !list(head.stores).length || typeof head.total !== "number" || typeof head.budget !== "number") return null;
  const but = [...(head.missing ? [`incomplete: ${head.missing} without a price`] : []), ...(head.total > head.budget ? ["over"] : [])];
  return `best: ${head.stores.join(" + ")} $${Math.round(head.total)} of $${Math.round(head.budget)}${but.length ? ` (${but.join(", ")})` : ""}`;
}

export const homeLine = (before, head, after) => [before, bestLine(head), after].filter(Boolean).join(" · ");

export function againstBudget(over) {
  return over > 0 ? `${cost(over)} over the budget` : over < 0 ? `${cost(-over)} under the budget` : "on the budget";
}

const missingSaid = (n) => `incomplete: no price for ${n} item${n === 1 ? "" : "s"}`;

// "groceries $174.00 + 1 more stop $10.00 + delivery $6.99"
export function partsLine(way, stopCost) {
  const stops = stopCost > 0 ? Math.round(way.stops / stopCost) : 0;
  return [`groceries ${cost(way.goods)}`, ...(way.stops ? [`${stops} more stop${stops === 1 ? "" : "s"} ${cost(way.stops)}`] : []),
    ...(way.fees ? [`delivery ${cost(way.fees)}`] : [])].join(" + ");
}

// What to buy at each store of a mix: [[store, ["2 × 2% milk 4 L, $15.98"]]]
export function shopping(week, mix) {
  return mix.stores.map((store) => [week.names[store], week.items.filter((i) => mix.buy[i.id] === store).map((i) => {
    const c = i.cells[store];
    return `${c.packs ? `${c.packs} × ` : ""}${c.product} ${c.size}, ${cost(c.cost)}`;
  })]);
}

// The first line of a store's column: what the whole list costs there alone.
export function storeTotal(s) {
  const said = [cost(s.total), againstBudget(s.over)];
  if (list(s.missing).length) said.push(missingSaid(s.missing.length));
  if (s.how === "delivery") said.push(`with ${cost(s.fee)} delivery`);
  if (s.short) said.push(`cannot be ordered: ${cost(s.short)} below the minimum of ${cost(s.minimum)}`);
  return said;
}

function mixCard(week, mix, first) {
  const gone = week.items.filter((i) => list(mix.missing).includes(i.id)).map((i) => i.name);
  const marks = el("div", "aiui-chips", el("span", `aiui-chip ${mix.over > 0 ? "aiui-over" : "aiui-drop"}`, againstBudget(mix.over)));
  if (gone.length) marks.append(el("span", "aiui-chip aiui-over", missingSaid(gone.length)));
  return el("div", "aiui-find" + (first ? " aiui-fresh" : ""),
    el("div", "aiui-find-head", el("span", "aiui-find-title", mix.stores.map((s) => week.names[s]).join(" + ")), el("b", "", cost(mix.total))),
    marks, el("p", "aiui-quiet", partsLine(mix, week.stop_cost)),
    gone.length ? el("p", "aiui-caveat", `No price here for: ${gone.join(", ")}`) : null,
    el("details", "", el("summary", "", "What to buy where"), ...shopping(week, mix).flatMap(([store, items]) =>
      [el("b", "", store), el("ul", "", ...items.map((t) => el("li", "", t)))])));
}

function swapCard(week, swap, current, choose) {
  const there = Object.hasOwn(current || {}, swap.item);
  const button = Object.assign(el("button", "aiui-open", there ? "Put it on the list" : "No longer on the list"), { type: "button", disabled: !there });
  button.addEventListener("click", () => {
    button.disabled = true;
    choose({ item: swap.item, name: swap.name, qty: swap.qty, size: swap.size, n: Date.now() });
  });
  return el("div", "aiui-find", el("div", "aiui-find-head", el("span", "aiui-find-title", `${swap.name} instead of ${swap.from}`),
    el("b", "", `saves ${cost(swap.saves)}`)),
  el("p", "aiui-quiet", `${swap.product}, ${swap.qty}${swap.size ? ` × ${swap.size}` : ""} at ${week.names[swap.store]}: ${cost(swap.cost)}, ${swap.said}`),
  swap.why ? el("p", "aiui-quiet", swap.why) : null, button);
}

function storeTable(week) {
  const head = el("tr", "", el("th", "", "Item"), ...week.stores.map((s) => el("th", "", week.names[s.store])));
  const totals = el("tr", "aiui-total", el("th", "", "The whole list there"), ...week.stores.map((s) => {
    const [first, ...more] = storeTotal(s);
    return el("td", "", el("b", "", first), ...more.map((t) => el("small", "", t)));
  }));
  const rows = week.items.map((i) => el("tr", "", el("th", "", `${i.name}`, el("small", "", `${i.qty}${i.size ? ` × ${i.size}` : ""}`)), ...week.stores.map((s) => {
    const c = i.cells[s.store] || {};
    return typeof c.cost !== "number" ? el("td", "aiui-none", "no price", el("small", "", c.why === "no price" ? "" : String(c.why || "")))
      : el("td", "", cost(c.cost), el("small", "", `${c.product}: ${c.packs ? `${c.packs} × ` : ""}${cost(c.price)} ${c.size}`), el("small", "", c.said));
  })));
  return el("div", "aiui-wide", el("table", "", el("thead", "", head), el("tbody", "", totals, ...rows)));
}

function weekParts(week, current, choose) {
  const mixes = list(week.mixes), swaps = list(week.swaps);
  const parts = [el("h4", "", "Best mixes"), ...mixes.map((m, n) => mixCard(week, m, n === 0))];
  if (!mixes.length) parts.push(el("p", "aiui-quiet", "No order can be made with this list."));
  if (swaps.length) {
    parts.push(el("h4", "", "To fit the budget"), el("p", "aiui-quiet",
      `With all of these the best mix is ${cost(week.with_swaps)} of ${cost(week.budget)}. The list changes only when you choose one, for the next run.`),
    ...swaps.map((s) => swapCard(week, s, current, choose)));
  }
  parts.push(el("h4", "", "Each store alone"), storeTable(week), el("p", "aiui-quiet", "Before taxes and deposits."));
  return parts;
}

// `items`: the opened results, newest first; `current`: {id: name} of the list as it is now.
export function weekView(items, runs, data, shut, choose, acts) {
  const all = items.filter((i) => i.content.group === "week"), weeks = all.filter((i) => !i.hidden);
  const box = el("div", "aiui-finds");
  if (weeks.length) box.append(moment("aiui-chip aiui-found", "Prices of ", weeks[0].when), ...weekParts(weeks[0].content, data.current, choose), hideLine(weeks[0], acts.move));
  else if (all.length) box.append(el("p", "aiui-quiet", "All weeks are hidden. The next one comes with the next run."));
  else box.append(el("p", "aiui-quiet", "The first plan of a week comes with the next run."));
  const short = (w, line) => {
    const best = list(w.content.mixes)[0];
    return el("div", "", el("p", "aiui-quiet", moment("", "", w.when), best
      ? ` ${best.stores.map((s) => w.content.names[s]).join(" + ")} ${cost(best.total)} of ${cost(w.content.budget)}` : " no order"), line);
  };
  if (weeks.length > 1) {
    box.append(el("details", "", el("summary", "", "Earlier weeks"), ...weeks.slice(1).map((w) => short(w, hideLine(w, acts.move)))));
  }
  if (runs.length) box.append(el("h4", "", "Last run"), runList(runLines(runs, data.sources)));
  const hidden = hiddenBox(all.filter((i) => i.hidden), acts, short);
  if (hidden) box.append(hidden);
  if (shut) box.append(el("p", "aiui-bad", `${plural(shut, "week")} cannot be opened: changed, or sealed for another key.`));
  return box;
}

// The line on Home. A tab without the key has the line without the best mix.
export async function drawHeadline(data, alive, put) {
  const draw = (head) => {
    const node = el("div", "aiui-finds aiui-home-line", homeLine(data.before, head, data.next ? "next run " : null));
    if (data.next) node.append(moment("", "", data.next));
    if (alive()) put(node);
  };
  draw(null);
  const typed = await fromTab(4);
  if (!typed || !alive()) return;
  const sodium = await sodiumHere();
  const pair = await keyPair(sodium, typed, data.locked);
  const head = open(sodium, pair, { kind: "headline", owner: data.locked.owner, agent: data.agent, id: data.agent }, data.headline);
  pair.privateKey.fill(0);
  draw(head);
}
