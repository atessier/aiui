# The agents' runner

Runs on the rig, from a systemd timer every 5 minutes, and searches for the agents that are due or were asked to run ("Run now"). The rules it follows
are in `../AGENTS-CRYPTO.md`, sections 8 to 10. It shares `python/agent_format.py`, `python/places.py`, `python/schedules.py`,
`python/shopping.py` and `python/grocery.py` with the app and nothing else.

## What one start does

1. Takes the lock (`lock.py`), which says its process and since when. If another run has it, logs "waiting for lock" with both and ends. A
   lock whose process is gone, or that is older than `max_minutes` + 5, is cleared, and the log says so.
2. Asks Firestore for the active agents, one read for each. Those with a request come first, then those whose
   `next_run_at` has come, the longest waiting first. If there are none it ends here, without reading the secret.
3. Claims the agent, which clears the request and sets the next run by its schedule (`python/schedules.py`), and looks at its kind. `deal_finder.py` runs a deal finder and
   `grocery.py` a grocery planner; another is refused, and the run document says so. Steps 4 and 5 are the deal finder's.
4. Makes a plan of the brief, once: a model turns it into searches, acceptable products, what they must have or not be, and what a
   bundle is. A new plan is made when the brief changes, but not for another city or distance.
5. Searches, and drops by code what is outside the price, the area or the delivery, a shop or a category. The model then judges the new
   listings, 10 in a call: match, partial, bundle or drop, each with 1 to 3 reasons that quote the listing. What it is not asked
   about, or answers badly, is scored by the words of the brief. It keeps what is new or cheaper than before.
   After each step it writes how far it is to the run's own document, at most every 3 seconds (`progress.py`).
6. Seals the results and the run's report for the owner and writes them, the memory and the time of the run in one
   commit, or none of it if the agent was changed meanwhile.

At each start it stores `run_now_per_day` and `run_now_gap_minutes` in Firestore (`aiui_runner/state`), as the page cannot read the
config: a change there holds from the next start on, within 5 minutes.

`max_minutes` is a hard limit for one start. When it is reached, the searches and the model call that are under way are given up, what is
judged by then is saved, and the card says "This run was stopped at the time limit" with what is left. Listings that nobody judged are
not remembered, so the next run finds them again. Agents that were not reached go first at the next start. A start that hangs all the same
ends itself 3 minutes after the limit.

Without a running model, or without a plan that can be used, the first line of the brief is searched and matched by its words
alone, and the card says "basic matching". What was not found that way is judged once a model runs.

The plan names every acceptable item from the cheapest to the most that a single item may cost, what the model thinks each
sells for, and what a buyer may not expect of it ("no display output, passive cooling"), which the card shows beside it, and with each
result whose title names that item. The program
takes out what is above that price, unless the brief names it, and any must-have that the brief does not say.

## The grocery planner (`grocery.py`)

Reads the grocery MCP through the same proxy, server name `grocery`: `price` for each item of the list, and `deals` if the week is over the budget.
It never writes there. The arithmetic is in `python/grocery.py`, in cents, and no model has a part in it.

- An item is asked by its name. The cheapest rows that cover the amount count: a flyer that is valid today before a regular price, whole packs, "3 for $9" as
  three. A pack may be up to 10% short (450 g for 454 g). A price whose size cannot be compared with the list's counts as missing.
- The total of a mix is groceries + delivery fees + the cost of each store in person after the first. A mix with fewer missing items goes
  first, then the cheaper one. A delivery under its minimum cannot be ordered; items are moved to it if that is the cheapest way to reach it.
- With a long list and high minimums the sums are counted in steps of some cents, so the mix that is found may cost a little more than the best.
- Over the budget, the model picks swaps from the deals at the stores of the best mix. Code works out each saving, drops what saves
  nothing or has a name that meets an allergy, and keeps 5.
- Allergies are looked for in the names of items only. Labels must still be read.
- With an empty list, or a dataset that does not answer, there is no week, and the card says why.

## What is searched (`hunt.py`)

Free: Kijiji, Facebook Marketplace, the `shopping_sites` and the web, at most `max_free_searches` (20) a run. Paid: Shopping search,
at most `max_paid_searches` (2). A search in the cache does not count.

1. The plan's one or two broad queries ("GPU 16GB", "carte graphique 16 Go"), at every free source, and the first of them in Shopping
   search. If the model gave none, the first query of each source.
2. With what is left, single items of the plan by name: the item that the fewest sources were asked for, the cheapest of these first, at
   the source that was asked the least in this run. What was asked is kept in the sealed plan, so the next run goes on from there, and
   each source is asked for each item in time. A search that failed is not counted as made. Shopping search has one of these a run
   with a paid limit of 2, and two when the broad query was in the cache.
3. A free search that finds nothing is made once more in simpler words, without brand and memory size, within the limit. One that
   failed is not: nobody knows then what the site has.

When serper.dev answers that it is out of credits, or with 402 or 403 (a refused key gives that too), no paid search is made for the rest of
the day, by the rig's clock, for any agent. The card says "Paid searches paused: Serper credits", and the free sources go on. With new
credits on the same day: `rm ~/.cache/aiui-agents/paid-paused`.

Up to 4 searches run at the same time, 2 at one site. Each has `search_timeout_s`, but never longer than the run has left. A source that
failed is not asked again in that run. The proxy makes one request every 10 seconds to a site, and its `fetch_search` serves one call
after the other: waiting there counts in `search_timeout_s`.

The run document, sealed for the owner, has what each source was asked, the estimated prices behind the order, and where each listing
went (`agent_format.FUNNEL`): each is counted once, under the first reason that holds for it, and the numbers add up to what was found.

A listing that says "for parts", "not working", "broken" or "as is", in English or French, is left out unless the brief asks for such.

Lines of the brief that begin with "also " add items, whatever the model makes of them. For a part (a GPU, a lens) the bundle is
"a complete system containing one of the acceptable items"; "no bundles" in the brief leaves all bundles out.

Kijiji and Facebook Marketplace are for pickup, the other sources for what ships. A brief keeps the sources, the city and the
"Ships from" that its delivery hides, and the runner does not use them.

"Shopping search" in a brief is the chats' `shopping_search` (Google Shopping, through serper.dev), with every offer of every seller,
shown under the seller's name, then the `shopping_sites` of the config, searched with the
proxy's `fetch_search`.

Amazon is one of the sellers: 14 of 40 offers for "RTX 3090", all with prices (2026-12-30, as the owner counted). There is no web
search of Amazon: a real one, restricted to amazon.ca, had no price in any field of its 10 results (2026-12-30). No page of Amazon is opened.

The app's own count of paid searches does not include these: every 4 hours they are 12 a day for each agent, and 6 more with "Run now".

The same product at several sellers (the same words in the title, within 5% of the cheapest price) is one result: the cheapest, with "also at:
..." for the others. `excluded_sellers` in the config, and "not from <seller>" in a brief, leave sellers out.

## Prices

| Price | A single item | A bundle: a larger thing with the item in it |
|---|---|---|
| below the minimum | dropped | dropped |
| up to the target | match | bundle |
| up to target × (1 + stretch) | partial, "$N above the target" | bundle, if the ceiling allows it |
| up to target × ceiling | dropped | bundle |
| above that | dropped | dropped |

Without a price that can be read it is in none of them, but under "Couldn't check the price": not unread, and not in the badge.
What the model says it is decides the column; the price rules are the program's, before and after the model. A match with
something missing or unknown is partial. US dollars are converted first, with the Bank of
Canada's rate (`rate.py`): read once a day and kept with its date in `cache_dir`. If it cannot be read the last one is used until it is more
than 7 days old, then `usd_to_cad` of the config.

## What its owner hid

"Hide" on the page puts the listing's fingerprint, and those of the same thing at other sellers, in `aiui_agents/<id>/hidden`, with the price that the result
had. The runner reads them after the searches, and once more after the model has judged; it never writes one, so that nothing it remembers can undo a hide.

- A hidden listing is no result, and is not judged. The card counts it as "hidden by you".
- When its price is at least `hide_reshow_drop_percent` (10) below that price it is a new result, whose first reason is "back: price dropped from
  $950 to $840", and it is hidden no longer. 100 keeps all of them hidden.
- One without a price there never comes back: it was hidden as "sold or gone", or had no price. Which reason it was, the runner is not told.
- A listing is known by its number: one that is posted again under a new number is new.

## What it cannot tell

- Where an offer ships from is on its page, which is not read. If the title, snippet or delivery that a search gives says it, the reason is "Ships
  from Canada". Else a .ca site or a price in CAD counts as Canada for the choice "Ships from", and the reason says "Priced in CAD; origin not
  stated" (the same for USD and the US). A bare "$" on a site that is not Canadian says nothing: "Doesn't say where it ships from".
- Distance is for pickup only (Kijiji, Facebook Marketplace), as the crow flies between cities, from the table in `python/places.py`: a listing says its city, not its
  street. A listing from a city that is not there is "partial", with "Its distance is not known". A suburb is
  searched through Montréal, Toronto or Ottawa, the only ones Kijiji can be asked for, and distances are from the suburb. The
  page refuses a city over 60 km from all three; an older brief with one has Kijiji and Marketplace as failed sources.
- In basic matching, what to look for is the first line of the brief, by its words, and is matched with the title of a
  listing. From the lines after it, only "no ..." and "not ..." are read.
- A page of Amazon that the free web search finds is left out if its result has no price, and the run says how many were.
- A search gives a title and a price, rarely more. The model judges by that, not by the page of the listing.
- That the quoted words are in the listing is checked, and its numbers. That they prove the reason is not.
- In basic matching, a whole PC counts as having a motherboard, a CPU, memory, a case and fans, though its title does not say so. A model
  or a size (4060 Ti, 16 GB) must be said. Shops and categories are told from their words, in English and French.
- A web page without one plain price is read by a model. If no model can, it is left out, and the run says how many were.
- A seen listing is known by its number. One that is posted again under a new number is new.

## Set up, once

Google Cloud (replace PROJECT). The service account can use Firestore and this one secret. Firestore's own roles do not go
by collection, so it can reach all of that database, not only the agents.

    gcloud iam service-accounts create agents-runner --project=PROJECT --display-name="aiui deal finder runner"
    gcloud projects add-iam-policy-binding PROJECT --condition=None --role=roles/datastore.user \
      --member=serviceAccount:agents-runner@PROJECT.iam.gserviceaccount.com
    gcloud secrets add-iam-policy-binding aiui-agent-key --project=PROJECT --role=roles/secretmanager.secretAccessor \
      --member=serviceAccount:agents-runner@PROJECT.iam.gserviceaccount.com
    install -d -m 700 ~/.config/aiui-agents
    gcloud iam service-accounts keys create ~/.config/aiui-agents/service-account.json \
      --iam-account=agents-runner@PROJECT.iam.gserviceaccount.com
    chmod 400 ~/.config/aiui-agents/service-account.json

The gateway key `aiui-agents` (section 10) goes into `~/.config/aiui-agents/gateway-key`, also `chmod 400`. Without
`models` in the config it is not needed.

For Shopping search, the serper.dev key goes into a file of its own, also `chmod 400`, named by `serper_key_file` in the config.
Without it, a run says that Shopping search failed: no key.

The runner itself:

    ./install.sh --check        # what it would do
    sudo ./install.sh           # again after an update of the code; the config is kept
    # fill in /etc/aiui-agents/config.toml
    cd /opt/aiui-agents
    venv/bin/python -m runner --config /etc/aiui-agents/config.toml --check
    sudo systemctl enable --now aiui-agents.timer

`sudo ./install.sh --undo` removes what the install added, and no key file.

## Look at it

    journalctl -u aiui-agents -n 30         # agent ids, counts, times and failed sources, never a brief
    venv/bin/python -m runner --config /etc/aiui-agents/config.toml --list
    venv/bin/python -m runner --config /etc/aiui-agents/config.toml --agent ID --now

Tests: `python/tests/test_runner.py`, on saved answers only.
