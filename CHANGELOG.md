# Changelog

## v1.1.1 (2027-01-02)

Docs only: the README's agents section states the rules agents follow (public search results, no getting around bot protection, each site's terms, never restricted models).

## v1.1.0 (2027-01-01)

The first public release since v1.0.4. It has all of v1.0.5 to v1.0.17, whose own sections are below.

New: agents, which are optional and need a machine of your own, a Google Cloud project and tools that are not in this
repository (README, "Agents (optional)"). Without them the app works as before.

- **Deal finder**: describe what you want in plain words, with a target price, a place and a schedule. A model turns the
  brief into searches and judges what is found; the program applies the rules on price, distance and delivery. Sources are
  Kijiji, Facebook Marketplace, Google Shopping, shops you choose and the web. Results are matches, partial matches and
  bundles, each with its reasons.
- **Grocery planner**: a weekly list for the household, priced at three stores, with the cheapest mix of stores against a
  budget and swaps from the week's deals. Prices can be read from a photo or a PDF of a receipt or flyer.
- The card of an agent shows its plan, how far a run is, and where every listing went. "Run now" asks for a run at once.
- A result can be hidden, with a reason. It comes back only if its price drops enough.
- What an agent finds is encrypted for its owner and opened in their browser only. The brief can be read by the server.

Chat:

- Attached files go to the model whole when they fit, instead of being cut at 40,000 characters. Very long messages and
  attachments are saved with the chat.
- A message that needs more than your remaining tokens for the day is refused before it is sent.

Home and Account:

- Home has three cards, Chat, Agents and Account, with a line for each agent. The API keys are a section of the Account page.
- Times are in your own time zone, which can be chosen on the Account page.
- The address of a page opens that page in a new tab too.

Names:

- The models that only owners see are called "restricted" everywhere: in the `restricted` field of the gateway's and rig-switch's
  catalogues, in the code and in the texts. Who sees which model is as before.
- This version needs a rig-gateway and a rig-switch whose catalogues have that field. An entry without it counts as restricted: it is
  hidden from everyone but the owners where the app talks to rig-switch itself, and agents do not use it.

## v1.0.17 (2026-12-31)

- Agents: "Hide" on each result, of a deal finder and of a grocery planner, with a reason if one is chosen: not interested, wrong item, sold or gone,
  too far. It leaves the list at once, and no longer counts in the New badge or on Home. "Show hidden (N)" at the end of the results has them, with "Unhide".
- A hidden listing stays hidden on later runs, until its price is at least `hide_reshow_drop_percent` (10) below the one it was hidden at. Then it is a
  new result that says "back: price dropped from $950 to $840". What is "sold or gone" never comes back, nor what had no price.
- The reason is sealed in the browser with the owner's key. The server has the listing's fingerprint, that it is hidden, and its price then.
- After 3 listings of one item of the plan were hidden as "wrong item", the card suggests a line for the brief, "Add: not Radeon Pro W7700?". Only a
  click adds it, and the next run then makes a new plan.
- Agents: without a model, a line "not Radeon Pro W7700" leaves out that product, and no longer all that say "Radeon".
- The runner must be installed again for this version (`runner/install.sh`). Results that an older runner found can be hidden, but their listing
  comes back at any lower price.

## v1.0.16 (2026-12-30)

- Agents: a second kind, "Grocery planner". It has the household, the weekly budget, the postal code, how each store is used (Super C, Maxi, Voilà: in
  store, delivery with its fee and minimum, or not), what one more stop is worth, and the weekly list. A model proposes the list; what the owner adds,
  changes or removes stays that way.
- Every Thursday at 9:00, or as scheduled, it prices the list from the grocery MCP's data and works out, by code, the whole list at each store and the best
  mix of 1, 2 and 3 stores against the budget. Each price says where it is from and of when; an item without one makes a total "incomplete".
- Over the budget, a model proposes up to 5 swaps from this week's deals, each with its saving. The list changes only when the owner chooses one.
- Prices from a photo or a PDF of a receipt or a flyer: a model reads them, the owner corrects them in a table, and only "Save these prices" sends them.
- Home has the best mix of a grocery planner, which the browser opens with the owner's key.
- Chats can use the grocery data (deals, price, history, status). They can never write to it, whatever `AIUI_MCP_TOOLS` says.
- The runner must be installed again for this version (`runner/install.sh`).

## v1.0.15 (2026-12-30)

- Home is three cards of one size: Chat, Agents, Account; one below the other on a phone. The Account card says who is signed in and what they used
  today, and leads to the API keys, which are a section of the Account page with all they had. /keys opens that section.
- An address (/account, /agents, /keys) opens its page in a new tab too; until now asking for the encryption key led to Home.
- Every time is in the user's time zone: "Wed 9:50" within a week, else "Dec 28, 14:44", with the zone's name (EST, EDT) on hover. The zone is the
  browser's unless one is chosen on Account, and America/Toronto when neither is known. What is stored has not changed.
- Agents' schedules follow when another zone is chosen on Account, and the card says so. An exported chat has its times in the user's zone, and named.

## v1.0.14 (2026-12-30)

- Home has the agents beside the chats and the API keys, a line for each: its name, kind and status (with the step of a run that goes on), how many
  results are new, when it last ran and how many it kept, and its next run. The name opens its results. Without agents, "Create one" opens the form.
- Agents: the runner stores how many results the last run kept, a number in clear, for Home.

## v1.0.13 (2026-12-30)

- Agents: every offer that Shopping search returns is found and counted. Offers with the same seller and title took each other's place (3 of 40 in
  a real answer), and one without a link was left out. Of several with one name the cheapest is kept; the others count as found twice.
- Agents: "Last search" says for Shopping how many offers each seller had and where they went: "Newegg.ca 12: 9 above $720, 2 not acceptable, 1 kept".
- Agents: a result says "Ships from Canada" only if the listing does. If just its price or its .ca site suggests it, it says "Priced in CAD; origin
  not stated"; the same for US dollars. What counts as Canadian has not changed otherwise.

## v1.0.12 (2026-12-30)

- Agents: while an agent runs, the runner's log has a line for each step: the plan, the start and the end of each search, each batch that is
  judged, and saving. With agent ids, source names, numbers and times only.
- Agents: the card says how far a run is, "Searching 7 of 20 · Facebook Marketplace · 2 min 10 s", "Judging 2 of 4", "Saving results", and
  looks again every 5 seconds until the run ends. Then it shows what was found, without a click.
- Agents: "Running now" is said only once the runner has begun that agent. Before, the card says "Queued: waiting for the runner (next check at 9:05)"
  or "Queued: another run is in progress (since 8:50)"; and of a run that stands still "No progress for 3 min (step: searching)" or
  "Run over its time limit". A run that broke off with the machine is over at the runner's next start.
- Agents: `max_minutes` is a hard limit: searches and model calls under way are given up, what is judged is saved, and the card says that the run was
  stopped at the time limit and what is left for the next one. Agents that were not reached go first then.
- Agents: the runner's lock says its process and since when, also to who runs an agent by hand. One whose process is gone, or that is older
  than `max_minutes` + 5, is cleared.
- Agents: how often "Run now" can be used is in the runner's config: `run_now_per_day` (0, the default: no limit) and `run_now_gap_minutes` (5).
  Until now it was 3 a day and 30 minutes apart. The runner stores them at each start, where the page reads them.
- Agents: a result shows what a buyer may not expect of the item of the plan that it is, under its reasons: "Note: no display output, passive cooling".
- Agents: "Agents" in the sidebar always goes to the list of agents, with no results open. Open results have a link "← All agents" above
  and below them, and the browser's back button goes from them to the list, also after a look at the results of several agents.

## v1.0.11 (2026-12-30)

- Agents: free and paid searches have a limit each: 20 free (Kijiji, Facebook Marketplace, Canada Computers, the web) and 2 paid
  (Shopping search) for each run. `max_free_searches` and `max_paid_searches` in the runner's config replace
  `max_searches`, which is read as the paid limit when that is not there.
- Agents: every run begins with one or two broad searches, in English and French ("GPU 16GB", "carte graphique 16 Go"), at every
  free source, and one of them in Shopping search. The searches that are left go to single items of the plan, the cheapest first,
  each at another source, and the next run goes on from there. A plan of 15 items is gone through in two runs. Plans are made again
  at the next run.
- Agents: a free search that finds nothing is made once more in simpler words, without brand and memory size. "Searched" on the
  card shows it: "Nvidia Tesla P40 24GB (Kijiji, Kijiji again as “Tesla P40”)".
- Agents: up to 4 searches are made at the same time, 2 at one site, so that a run of 20 ends in its time. None goes on after the
  end of the run.
- Agents: the plan says what a buyer may not expect of an item, and the card shows it: "Nvidia Tesla P40 24GB (no display output,
  passive cooling)". A line "not ..." in the brief takes such items out, as before.
- Agents: "Last search" says where the listings went: "84 found · 31 not acceptable · 22 above $720 · 13 no price · 1 kept". Each is
  counted once, under the first reason that holds for it, and the numbers add up. They are sealed for the owner and in no log.
- Agents: Amazon is one of the sellers of Shopping search, and no source of its own: Google Shopping has its offers, with their
  prices. The web search restricted to amazon.ca is gone: 0 of 10 results of a real one had a price in any field. All the offers of an
  answer are read, and not only the first ten. Agents with Shopping search keep it, and nothing needs to be set. No page of Amazon is opened.
- Agents: when serper.dev is out of credits, or answers 402 or 403, no paid search is made for the rest of the day. The card says "Paid
  searches paused: Serper credits", and the free sources go on.
- Agents: US dollars are converted with the Bank of Canada's rate, read once a day. If it cannot be read, the last one is used for up
  to 7 days, then `usd_to_cad` of the config. The run says which it was, and a converted price shows the rate and its date on hover.

## v1.0.10 (2026-12-30)

- Agents: the form goes from what to look for to prices, delivery, sources and schedule, each under its heading. It asks only
  what the delivery needs: no city and distance for shipped only, no "Ships from" for pickup only, and the sources of that
  delivery. What is hidden is kept, and not used.
- Agents: Facebook Marketplace is a source of its own, for pickup, and no longer part of Shopping search. Agents from before
  have it if they had Shopping search.
- Agents: the card says "Plan: made at the next run" until there is a plan of the brief as it is.
- Agents: a must-have of the plan is one that the brief says; the program removes any other, such as "working and tested".
  A listing that says "for parts", "not working", "broken" or "as is", in English or French, is left out unless the brief asks
  for such. Plans are made again at the next run.
- Agents: the plan names every acceptable item from the cheapest up to the most that a single item may cost, and nothing above. The
  cheapest are searched first, in every source, and the next run goes on where the last one stopped.
- Agents: "Last search" says which items each source was searched for. That, and the estimated prices behind the order, are
  sealed for the owner as the results are.
- Agents: a listing without a price is no match, partial or bundle. It is under "Couldn't check the price", closed, below the
  others, and not in the badge; if a later run reads its price, it is a new find. Amazon's results without one are left out. The
  run says how many of each.
- Agents: the price and the place of a Marketplace listing are read as its page writes them: "CA$2,000 · In stock", "Listed in
  Montréal, QC". Without them such a listing was shown as partial, whatever it cost.
- Agents: an offer of Shopping search keeps its price when more is written beside it, such as "$649.99 used".

## v1.0.9 (2026-12-30)

- Agents: "How you get it" (pickup or shipped, pickup only, shipped only) and "Ships from" (Canada, Canada or US, anywhere).
  The distance is for pickup only: Kijiji and Facebook Marketplace. An offer that does not say where it ships from is partial.
- Agents: a price in US dollars is converted, shown as "≈ $N CAD", and "may add shipping and duties". Such listings had no
  price before.
- Agents: "Stretch" says how far above the target a single item may be (20% unless changed); above that it is left out. The
  bundle ceiling is for bundles only. The model is told the delivery and the limits; the program applies them.
- Agents: "Shopping search" keeps the offers of every seller, not only eBay's, and searches Amazon's results too, without
  opening a page of Amazon. The same product at several sellers is one result, "also at: ...". Sellers can be left out with
  "not from <seller>" in the brief.
- Agents: the city is chosen from a list, and accents and common misspellings are understood. A suburb is searched through
  Montréal, Toronto or Ottawa, and distances are from the suburb. Where none of these is near, pickup is refused and says so.
- Agents: "How often" an agent runs: every 2 to 24 hours, or every day, week or month at a time, in the owner's time zone.
  The card shows the next run. "Run now" does not move it.
- Agents from before get the new settings at the first read: pickup or shipped, from Canada, 20% stretch, every 4 hours. Their
  card says so until they are saved.
- Agents: a line of the brief that starts with "also " adds items to the plan. For a part, such as a graphics card, a complete
  system with it counts as a bundle, unless the brief says "no bundles".
- Agents: the plan names acceptable items across the whole price range, and those nearest the target are searched first.
- The runner's `shopping_sites` lists only the shops whose pages are searched: Canada Computers and Facebook Marketplace.

## v1.0.8 (2026-12-30)

- Agents understand a brief about anything. A model reads the whole brief once and makes a plan of it: what to search for,
  which products are acceptable ("or better" becomes their names), what it must have or not be, and what counts as a
  bundle. The card shows the plan; editing the brief makes a new one.
- Agents: a model says what each new listing is to the plan, with reasons that quote the listing. Price, distance, shops
  and categories stay rules of the program. A listing is judged once.
- Agents: while no model runs, search and matching go by the words of the brief as before, and the card says "basic
  matching".
- Agents: "Run now" asks for a run within 5 minutes, at most 3 a day for each agent and not within 30 minutes of its last
  run. The runner starts every 5 minutes instead of 15.
- Agents: each has a name, stored encrypted, and a kind. The only kind is "Deal finder". Agents from before get the
  first line of their brief as a name.
- The runner makes up to 12 model calls a run instead of 8, one of them for the plan of a new brief.

## v1.0.7 (2026-12-29)

- Agents: the target price takes a plain amount only (250 or 250.50). "250,100" was stored as 250100; now it is refused
  with a message, and the page shows the stored price back. The runner does not search for a brief without a valid target.
- Agents: an optional minimum price; listings below it are left out.
- Agents: whole PCs that contain what was asked are found as bundles, in English and French.
- Agents: ads of shops and categories are left out.
- Agents: a reason keeps words that belong together, such as "mid-range" and "4 RAM slots".
- Agents: eBay is searched with the shopping search that chats use, as it refuses the listing search.
- Agents: Best Buy is no longer searched by default, as it refuses the listing search.
- The brief says that only its first line drives the search.

## v1.0.6 (2026-12-29)

- New Agents page: up to 3 agents per person that look for deals, each with a brief: what to look for, a target price,
  a ceiling for bundles, an area and the sources to search. Agents can be edited, paused and deleted.
- The program that searches (`runner/`, on the rig, every 4 hours for each agent): Kijiji, shops and the web. A run says
  which sources failed and why, which model read the listings, and any limit it reached.
- What a model reads for an agent counts in its owner's tokens of the day.
- What an agent finds is sealed for its owner and opened in their browser only. The brief can be read by the server.
- The sidebar shows how many results are unread.
- Starting over with a new key, and "Delete all my chats", delete the agents too, and say how many.

## v1.0.5 (2026-12-29)

- Attached files go to the model whole when they fit its context, instead of being cut at 40,000 characters.
  A file that does not fit is cut at a paragraph or line, and the page says how much was sent.
- Very long messages and attachments are saved with the chat; they need the storage bucket.
- A message that needs more than your remaining tokens for the day is refused before it is sent, and says so.
- How much text fits is worked out from the tokens the model's engine counts, in one table shared by all users.
- A request the engine refuses as too long is cut and sent once more, instead of ending in an empty answer.

## v1.0.4

- Release notes for v1.0.2 and v1.0.3 completed; nothing else changed.

## v1.0.3

- A copy button under each message, yours and the model's: it copies the text as markdown.
- Ctrl+A (Cmd+A on a Mac) inside a message selects that message only; elsewhere it does what the
  browser always does. The "Select all" in a phone browser's own menu cannot be limited to a message.
- A round arrow above the input when the end of the last message is out of view: one tap scrolls to it,
  and while an answer is being written the page stays at its end until you scroll up.
- A listing search says "blocked by site", "login needed" or "(0 results)" instead of "no listings
  recognized" for all three.
- The logo is "aiui", without the underscore; the browser tab says "aiui" on every page, with an "a" as its icon.

## v1.0.2

- The Account page shows the version and the deployed commit.
- A long answer no longer has a scrollbar of its own: it grows with the page, and only code and wide
  tables scroll, sideways.
- What a model writes before a tool call and what it writes after it are separate paragraphs.

## v1.0.1

- The README links to rig-gateway and rig-switch.

## v1.0.0

First public release.

- Chat with your own models: any OpenAI-compatible server, or several machines behind rig-gateway.
- Streaming answers with the model's reasoning, and attachments: images, PDF, Word, text, data and
  code files.
- With rig-gateway: reading web pages, web and shopping search through Serper, the tools of your own
  MCP proxy, sources under each answer, personal API keys and usage figures.
- With Google Cloud: Google sign-in, access requests that an owner approves, saved chats that can be
  renamed, pinned, downloaded and deleted, and encryption with a key that only the person holds.
