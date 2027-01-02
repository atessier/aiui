# Agents: encryption plan (v1.0.6)

Status: **approved on 2026-12-29**, with libsodium's sealed box in place of the HPKE first proposed.
Section 7 has the decisions, section 8 the rules for the runner. "The agent secret" is the one in Secret Manager
named `aiui-agent-key`, unless `SECRET_AGENT_KEY` of the app and `agent_secret` of the runner name another.

## 1. How chats are encrypted today

- **User key**: 128 random bits, shown to the user once, never stored by the server (`vault.py`).
- **Data key** (DEK): 256 random bits. `users/<owner>.encryption_key` holds it wrapped:
  AES-256-GCM under HKDF-SHA256(user key, salt), bound to `["dek", owner, version]`.
- **All chat encryption and decryption is in Python on the server.** The user types the key in a
  Streamlit field, so it goes to the server. The server unwraps the DEK and keeps it in session memory
  until Lock or the end of the session.
- The server then hands the user key to the tab (`tab_key.js`, sessionStorage) so that a pause does not
  ask for it again. So the tab has what it needs to do its own decryption.
- "Change key" wraps the **same** DEK again. "Start over" deletes the wrapped DEK and makes a new one.
- `owner` = HMAC-SHA256(the owner secret, address), `session_store.owner_id()`. Agents use this function
  as it is; nothing here reads or changes that secret in another way.

## 2. The limit accepted for 1.0.6

"The private key never leaves the browser" can be kept literally: only browser code will compute it.
But it comes from a key that **passes through the server at each unlock**. While a session is unlocked,
a modified or compromised server could compute the same private key. It could also serve other
JavaScript, or store another public key.

What this design does give:

| Who | Can read results? |
|---|---|
| Somebody with a copy of Firestore | no |
| Somebody with Firestore and the agent secret | no (but can read the briefs) |
| The server as written, at any time | no: it has no code that opens results |
| A modified server, while or after the owner unlocks | **yes**, as for chats today |
| The runner on the rig | it sees each listing before sealing it; it cannot open it afterwards |

Closing that gap needs an unlock where the user key never reaches the server, for chats too (the
browser unwraps the DEK), and results keyed to the user key rather than the DEK. That changes the unlock
of every existing chat, so it is not proposed for 1.0.6.

## 3. Results: the owner's key pair

**Derivation, in the browser only**

1. The server sends the component the wrapped record (salt, wrapped, version) and the owner id: nothing
   secret.
2. The component takes the user key from this tab's sessionStorage and unwraps the DEK with WebCrypto.
3. X25519 private key = HKDF-SHA256(DEK, salt = owner id, info = `aiui agent results x25519 v1`), 32 bytes.
   Public key = `crypto_scalarmult_base` of it.
4. Both are derived again for each use and overwritten after it. Never in storage, never sent.
5. Only the public key goes to the server. Its key id is the first 16 hex digits of its SHA-256.

From the DEK and not from the user key, so that "Change key" keeps the pair and old results still open.

If the tab has no copy of the key (storage blocked), the component shows its own field. What is typed
there is not sent to the server.

**Sealing: libsodium's sealed box** (`crypto_box_seal`: X25519, XSalsa20-Poly1305, BLAKE2b)

- Rig: `nacl.public.SealedBox(PublicKey(key)).encrypt(payload)`, PyNaCl.
- Browser: `crypto_box_seal_open` of libsodium-wrappers **0.9.0** with libsodium 0.9.0, the files as npm
  has them, in `python/static/sodium/`, served by the app itself. No CDN. A test checks their SHA-256.
- The server has no function that opens a result, and PyNaCl is not in its requirements: only the tests use it.
- A sealed box cannot be tied to its place. So the place is **inside** the payload: version, kind
  (`result` or `run`), owner, agent id and document id. The browser refuses a payload whose place is not
  the one it was read from.

**Not provided:** proof of who sealed a result. Anybody with the public key and write access to Firestore
could add a false one. So the page treats results as untrusted: text only, links only http(s).

## 4. Briefs: the agent secret

- AES-256-GCM, random nonce, bound to `["brief", 1, owner, agent id]`.
- Key = HKDF-SHA256(secret, info = `aiui agent brief v1`). A third key is for the owner's address
  (section 10). A second key, info = `aiui agent memory v1`,
  is for the fingerprints. The secret itself is never used directly. The HKDF salt is empty.
- Each brief carries a short id of the key that sealed it. If the secret is replaced, the page says the
  brief must be entered again instead of failing.
- Source: Secret Manager, `aiui-agent-key`, unless `SECRET_AGENT_KEY` names another. The env var `AIUI_AGENT_KEY` is read only in dev mode
  (`AIUI_DEV_LOCAL`), so a fake value cannot reach the cloud.
- Missing, unreadable or shorter than 16 characters: "Agents are not enabled yet", creation refused on
  the server. The rest of the app is not affected.

## 5. What is stored where

| Place | In clear | Encrypted |
|---|---|---|
| `users/<owner>` | `agent_results_key`: public key, key id, date; `agents_unlocked_at`; `agents_changed_at`; `prefs.time_zone` (name, and whether it was chosen) | (the wrapped DEK, as today) |
| `aiui_agents/<id>` | owner, status (active, paused, away, deleting), `kind`, dates, `last_run_at`, `last_run_kept` (how many results the last run kept), `next_run_at`, `zone_notice` (its schedule followed the owner's time zone), `settings_notice`, `run_started_at`, `run_requested_at`, `run_requests`, `run_id`, `run_limit_at` | brief, incl. sources; name; schedule, with the owner's time zone; the owner's address (section 10); `plan`; all with server keys. `headline`: a grocery planner's best mix, sealed for the owner as a result is (section 11) |
| `aiui_agents/<id>/results/<random id>` | owner, date, unread, key id, `run_at` (its run), `hidden` | group, title, price, source, reasons, link, marks, item of the plan, the listing's fingerprints; `hidden_why`, the reason for hiding it (section 12) |
| `aiui_agents/<id>/hidden/<fingerprint>` | owner, the price when it was hidden, or none | nothing |
| `aiui_agents/<id>/runs/<random id>` | owner, date, key id | sources searched, what each was asked, which failed and why, the estimated price of each item of the plan, how many listings went where, and the rate of the US dollar |
| `aiui_agents/<id>/memory/<fingerprint>` | last price, and in US dollars if it was said in them | `verdict`: match, partial, bundle or drop, and for which plan; with the brief's key |
| `aiui_runner/state` | when the runner last started, when it must end, whether it is at an agent (not which), and the limits of "Run now" in its config | nothing |

- Visible to somebody reading Firestore: how many agents and results an owner has, when, how many are
  unread, and the last prices.
- **Fingerprint: HMAC-SHA256 with the memory key, not a plain hash.** Listing ids are public numbers, so
  a plain hash of site + id can be reversed by trying them all, which would say what a user looks at.
- The badge counts `unread`; nothing is opened for it. Home counts the same for each agent, and has the rest of its line from the
  agent's own document (and the progress of a run that goes on): it reads no result, no finished run, no brief and no plan. Showing results sends back only their ids.
- The fingerprint is over `["listing", 1, owner, agent id, site, listing id]`, so two agents that saw the same
  listing do not have the same one.
- 3-agent limit: the agents are counted and the new one is written in one commit that fails if
  `users/<owner>` changed since, and that changes it. So two tabs cannot pass the limit together.
- Every read and write checks `owner` on the server; another owner's agent answers "not found".

## 6. Situations

| Situation | What happens |
|---|---|
| Existing user | At the next unlock the browser computes the public key and the server stores it |
| **User who never unlocks again** | No public key. They have no agents either, as creating one needs an unlock and a stored public key. Nothing is ever sealed or stored in clear |
| User with agents who stops coming | The runner keeps sealing with the stored public key; results wait, unreadable, for the next unlock. The newest 200 results per agent are kept; after 30 days without an unlock the agent is `away` until its owner resumes it |
| No public key when the runner runs | The runner must skip the agent, never store in clear (section 8) |
| Change key | Same DEK, same pair, nothing to do |
| Lost key, start over | New DEK, new pair; old results can never be opened. Agents, results, runs, memory and public key are deleted with the chats; the confirmation says how many agents |
| Stored public key is not the browser's | Replaced at unlock, with a warning on the page. Results under another key id are listed as "cannot be opened" |
| Lock | sessionStorage and the key in memory are cleared, the results leave the page |

## 7. Decisions (2026-12-29)

1. The limit in section 2 is accepted for 1.0.6.
2. Libsodium's sealed box: PyNaCl on the rig, libsodium-wrappers pinned and bundled in aiui.
3. The sentence on the page: "The brief is readable by the server so it can search; saved results open
   only with your key."
4. Fingerprints are HMAC-SHA256 under a key derived from the agent secret.
5. "Start over", and "Delete all my chats", which also ends the key, delete the agents too. The
   confirmation names how many.
6. The newest 200 results per agent; pause after 30 days without an unlock.
7. The runner reads the agent secret on the rig. **So the rig can read every user's briefs**, not only the
   owner's: whoever has the rig and read access to Firestore has them all.

## 8. Rules for the runner

`python/agent_format.py` has the format and needs neither Streamlit nor Firestore: `Keys` (brief,
fingerprint), `payload`, `seal`, `is_away`. The page does not enforce what is marked (runner).

1. Run only agents whose status is `active`. Read the status again just before writing.
2. No `agent_results_key` in `users/<owner>`: skip the agent, never store in clear. (runner)
3. Read the public key again at each run: after "start over" it is another one. (runner)
4. `is_away(agents_unlocked_at)`: set the status to `away` and do not run it. (runner)
5. After a run delete all but the newest 200 results. (runner) The page never shows more.
6. Write the run document also when a source failed, with the reason.
7. One result document per find, with `unread: true`, or false if its price could not be read. A lower price is a new result with `dropped_from`.
8. Nothing of a brief or a result goes to a log.

## 9. The runner

In `runner/`, with its own `README.md`. How it keeps the rules of section 8:

- Agent, profile and public key are read again after the searches. Results, memory, the run document and `last_run_at`
  are one commit, on the condition that the agent is as it was just read. A pause, an edit or a delete in between leaves nothing.
- A run that breaks still counts as one, so that it does not search and spend again after 5 minutes.
- The run document has, besides the sources: `model` (its id, or none), `model_calls`, and `notes` (limits reached, why no
  model was used, how many web pages were left out). The page shows all of them.
- Searches are shared for an hour, on the rig's disk: encrypted under a fourth key (info = `aiui agent search cache v1`),
  in files named by an HMAC, and removed at the first start after the hour.
- Only `runner/log.py` writes to the log, and only known events, reasons, agent ids and numbers. Of an exception it
  writes the class. The logs of the libraries are off. A test runs the whole program and looks for the brief's words.
- What a model says is checked: a price or a city that is not in the listing's own text is not taken, nor a reason whose
  quoted words are not in it.
- **Since v1.0.8 the model gets the brief's text** ("What to look for") and the sources, once, to make the plan; then the plan
  with the listings. Since v1.0.9 also the delivery and the price limits. Not the city or the name. It goes through the gateway to a model on the rigs, as chats do.
- **What the sites are asked are the model's words**, from the whole text and not from its first line only. The model is told to
  put nothing private in them, and nothing can check that. So a brief should hold only what a site may know.
- The plan (`plan`) and the name are sealed as the brief is, with its key, each bound to its own purpose. The plan carries a keyed hash
  of all that the model is told: another hash, another plan. A verdict carries it too, so that after an edit
  what was dropped is looked at again.
- A run is claimed before it begins: one conditional write clears `run_requested_at` and sets `run_started_at`. Of two starts that
  saw the same request one fails there. The limits of "Run now" are checked by the app, on the document the write is
  conditioned on.
- The next run is set when a run is claimed, from the schedule; "Run now" leaves it where it was. It is in clear, as the
  runner looks for what is due without opening anything: so whoever reads Firestore sees when an agent runs, as before.
- While a run goes on, its document `runs/<id>` has in clear how far it is, for the card: the step, the name of the source, counts and times,
  never a query, a title, a price or a place. `log.py` decides what may be in it, as for the log. The sealed report takes its place
  at the end; a run of which nothing is kept leaves no document. It is a document of its own so that the owner can edit or pause the agent meanwhile.
- `kind` is in clear: it says that somebody has a deal finder, not what for. A kind that the runner does not know is not run, its brief
  is not opened, and the run document says so.

## 10. Whose tokens the runner spends

Status: **approved on 2026-12-29**, with the models as an ordered list in the runner's config.

### How a chat is counted today

Read in rig-gateway 1.1.0 (`gateway.py`) and aiui (`rig_gateway.py`):

- aiui sends its own key and the header `X-Rig-End-User: <the signed-in email, in lower case>`.
- The gateway honours the header only for keys named in `app_keys`, and only if it is an email address.
  It then counts the chat twice: against the app's key, and against that person.
- With `account_daily_tokens`, the person's counter is one daily total over all apps and keys. Over it, the
  answer is 429 `person_daily_tokens`. Limits are checked before a call and tokens are counted after it.
- **For any other key the header is ignored without an error.** The tokens then count for the key only.
- The counter's name is the address exactly as sent. Another letter case would be another person.

### What is missing

The runner has the owner id from Firestore, an HMAC. The gateway needs the email address. The one cannot be
turned into the other without the owner secret, which the runner must not have, and which only allows
checking an address, not reading it.

### How the runner does it

**The page stores the owner's address with the agent, encrypted, and the runner sends the header.**
No gateway code changes.

1. `aiui_agents/<id>.account`: the address in lower case, AES-256-GCM under a third key from
   the agent secret (HKDF, info = `aiui agent account v1`), bound to `["account", 1, owner, agent id]`.
   Written when an agent is created or edited. This is a small change in `python/agent_format.py` and
   `python/agents_store.py`, outside `runner/`.
2. The runner has its **own gateway key**, not aiui's: it can be limited and revoked alone, and the usage
   log tells its calls from chats. No `--switch` and no `--restricted`: it never starts a model.
3. Each model call carries that key and `X-Rig-End-User` with the decrypted address, one agent at a time.
4. No address that can be read (none stored, or another agent secret): **no model call** for that agent.
   It never falls back to the runner's own budget. Plain parsing goes on, and the run document says so.
5. 429 `person_*`: no more model calls for this owner in this run; the run document says that the daily
   limit was reached. 429 `app_*`: the same for all agents of this run.
6. The model: `models` in the runner's config, an ordered list of ids. A run takes the first that is running
   and not restricted, by the gateway's catalogue, and never starts one. None running, or an empty list:
   plain parsing only. The run document has the id of the model, or says that there was none.
7. The address is under rule 8: never in a log, an exception or a traceback, nor in the run document.

### What this changes for privacy

- Firestore alone still does not tell who an owner is.
- **Firestore and the agent secret together now do**, for people who have agents. Before, they gave the briefs but
  not whose they were. The rig has both.
- The gateway's usage log already has the address of everybody who chats through aiui. It will also have
  it for the runner's calls: when, which model, how many tokens, never the text.

### Other ways, not taken

| Way | Why not |
|---|---|
| Header with the owner id | The gateway refuses what is not an address, and it would be another counter than the chats' |
| The gateway maps owner ids to addresses | It would need the owner secret or a list from aiui, and a gateway release |
| Only the runner's key is limited | The tokens would not count for the owner |

### What is set up by hand, before the first run

1. A new gateway key, named `aiui-agents`, on the gateway's machine. The name must be in `app_keys`, or the tokens
   silently do not count for the owner. Commands:

   ```bash
   sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml adduser aiui-agents --region REGION
   # its own ceiling, all owners together: 60 calls a minute, 2,000,000 tokens a day
   sudo /opt/rig-gateway/rig-gateway --config /etc/rig-gateway/gateway.toml set-limits aiui-agents --rate 60 --daily-tokens 2000000
   sudoedit /etc/rig-gateway/gateway.toml      # app_keys = ["my-app", "aiui-agents"], keeping what is there
   sudo systemctl restart rig-gateway          # ends the chats that are being answered
   ```

   `adduser` prints the key once. The runner reads it from the file that `gateway_key_file` names.
2. The model ids, in order, in `models` of the runner's config.
3. A check that it counts, as the gateway does not say when it ignores the header: after the first run,
   "Today" on the owner's Account page must have gone up.

## 11. The grocery planner (v1.0.16)

The second `kind`, `grocery_planner`, in clear as the first. The keys and the rules above hold for it; this is what differs.

- **Brief**: household (ages, allergies, dislikes), budget, postal code, stores with fee and minimum, the cost of a stop, and the list. Sealed whole
  under the brief's key, so the server and the rig can read it.
- **The week is one result**, `group: "week"`, sealed for the owner. The card opens it in the browser, as any result.
- **`headline`** in the agent's document is a sealed box too: kind `headline`, and the agent's id as its document id. It has the stores of the best mix, the
  total, the budget and how many items have no price. Home's server hands it on unopened, and the browser draws the line. So Home still
  reads no result and no brief.
- **What a model is told.** For the list: the ages, allergies and dislikes, the budget, and what the owner added or removed. For the swaps: the same people,
  the list with its costs, how much is over, and the week's deals. For a photo: the photo. Never the postal code, the agent's name or whose it is.
- **What the grocery MCP is told**: the names of the items and the stores. It runs on the rig and asks no site for them.
- **Photos and PDFs** are read in memory and not stored. What was read stays in the page's session until it is saved or discarded.
  `add_prices` is called from one place, `grocery_page.save_prices`, after "Save these prices". The saved prices are in the MCP's data
  **unencrypted and without an owner**: product, price, store, day, source. All who use the data see them.
- **Chats** never get a grocery tool that writes: `mcp_tools.is_denied` is asked when the list of tools is read and again at each call.
- A swap that is chosen goes from the browser to the server in clear, as it changes the brief, which the server can read anyway.

## 12. Hidden results (v1.0.17)

- **The browser seals the reason**, with libsodium's sealed box and the owner's own public key: kind `hide`, under the id of the result, so that it opens
  nowhere else. It is padded to one length, and there is a box also when no reason was given. The server gets the box, and has no code that opens it.
- What the browser says in clear when a result is hidden: which results, the listing's fingerprints (which are inside the sealed result, so the server cannot tell by
  itself which result is which listing) and the price. So from then on the server can tell that for the listings that were hidden.
- **"Sold or gone" shows in part.** The runner must know that such a listing never comes back, and it cannot open the reason. So the
  price is left out, as it is for a result that had none. Whoever reads Firestore sees that a listing never comes back; if the memory
  has a price for it, the reason was "sold or gone". The other three reasons look alike.
- The suggestion ("Add: not ...?") is worked out in the browser. The server learns of it when the owner accepts it: it is then a line of the brief, which
  the server can read.
- Deleting the agent deletes these too.
