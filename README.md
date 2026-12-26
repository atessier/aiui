# aiui

aiui exists so that you can chat with AI models on your own machines, without handing your
conversations to an AI company. Out of the box nothing you write is sent to a third party; web
search and Google Cloud do send data out, and both are off until you set them up. It is for people
who run models at home or for a small team and want a proper chat page for them.

It is a self-hosted web app, written in Python with Streamlit, that talks to your models in one of
two ways: directly to any server with an OpenAI-compatible API (`/v1/models` and streaming
`/v1/chat/completions`), or through **[rig-gateway](https://github.com/atessier/rig-gateway)**, a companion
project that puts several machines behind one address. With a Google Cloud project behind it,
several people can sign in, and each one's saved chats and attachments are encrypted with a key
that only they hold. Without any cloud it runs on your own computer, for one person, and keeps
chats only while the browser tab is open.

It is a proof of concept and has not had an independent security audit.

![A chat in aiui: an answer with the web search it used, its sources and the model that gave it](docs/screenshot.png)

*The app with made-up data.*

## Features

With either kind of model server:

- Streaming answers, with the model's reasoning in a folded box when it sends any.
- Attachments: images for models that can see, and PDF, Word, text, data and code files.

With rig-gateway:

- One model list for all your machines, showing which models are running.
- Tools the model can use in a chat: web search, shopping search, reading a web page and, if you
  run a server for it, making images. Pages it opened are listed under the answer as sources, and
  pages it only saw in search results as snippets.
- Web search comes from your own MCP proxy, or from Serper when there is no proxy.
- Personal API keys and usage figures on the Account page.

With Google Cloud:

- Google sign-in with a list of allowed people. Others can ask for access, and an owner approves
  or declines.
- Saved chats that can be renamed, pinned, downloaded and deleted.
- Encryption of saved messages, chat titles and attached images with the person's own key.

What the encryption does and does not do:

- The server can read a person's chats while they have them unlocked, and the model server sees
  every message sent to it.
- Dates and message counts are stored unencrypted, and so is which chats belong to the same
  person, under a code in place of the email address. The access requests are not encrypted
  either: name, email address, organisation and reason.
- Nobody can recover a lost key. The chats saved with it are lost too.

## How it fits together

```
  your browser
       |
     aiui               this repository: the chat page, sign-in, saved chats
       |
   rig-gateway          one address and one key for all machines; decides who may use what
       |
       |---- asks ----> rig-switch        one per machine: says what runs, starts and stops it
       |                     |
       |                     v
       '---- chats ---> model engines     llama.cpp or any other OpenAI-compatible server
```

[rig-gateway](https://github.com/atessier/rig-gateway) and
[rig-switch](https://github.com/atessier/rig-switch) are separate projects, and optional: aiui can also
talk to one or more model servers directly. That gives you the chat, without the tools and the
other rig-gateway features above.

**The MCP tool server is not published.** The author's installation has one for web search, page
search and image making, and it is not part of this repository or available elsewhere. Without it
you still have the tools built into aiui: reading a web page, and web and shopping search with a
Serper key. You can also connect an MCP proxy of your own (see below).

## Requirements

- **Python 3.12**, with `venv` and `pip`, and `git`. Other versions are untested.
- **Something that answers chats**, already running: an OpenAI-compatible server (llama.cpp's
  `llama-server`, for example), or a rig-gateway and a key for it.

Optional:

| What | What it adds |
|---|---|
| A Google Cloud project | Sign-in for several people (Google OAuth), saved chats (Firestore), saved images (Cloud Storage) |
| A [Serper](https://serper.dev) key | Web search in Chat when no MCP proxy offers it, and shopping search. Needs rig-gateway |
| SearXNG, behind an MCP proxy | Web search in Chat. aiui does not call SearXNG itself: it calls a tool named `web_search` on an MCP server named `safe-web`. Needs rig-gateway |

## Quick start, on your own computer

This uses the local development mode: no sign-in, no cloud, and only this computer can open the
page. The values in the `export` lines are examples; change them to yours.

**1. Get the code**

```bash
git clone https://github.com/atessier/aiui.git aiui-app
cd aiui-app
```

**2. Install**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r python/chat/requirements.txt
```

**3. Say where your models are**: one of these two.

An OpenAI-compatible server:

```bash
export MODEL_SERVER_KEY=example-key
export LLM_BACKENDS='[{"label": "my-server", "url": "http://127.0.0.1:8080/v1", "key_env": "MODEL_SERVER_KEY"}]'
```

`key_env` is the name of the variable that holds the key. If your server needs no key, leave the
first line out.

Or a rig-gateway:

```bash
export AIUI_GATEWAY_URL=http://127.0.0.1:9000
export AIUI_GATEWAY_KEY=example-key
```

**4. Start it**

```bash
export AIUI_DEV_LOCAL=1
streamlit run python/hub.py --server.address 127.0.0.1 --server.port 8501 --server.headless true \
  --browser.gatherUsageStats false
```

The last option turns off the usage statistics that Streamlit, the framework, otherwise sends to
its makers.

Open <http://127.0.0.1:8501> and choose **Chat**. A red bar says that there is no sign-in: that is
the development mode. `Ctrl+C` in the terminal stops the app.

**Optional settings**, before step 4:

```bash
# with rig-gateway: the Serper key, for web search and shopping search
export SERPER_KEY=example-key
```

```bash
# with rig-gateway: your own MCP proxy, for more chat tools
export AIUI_MCP_URL=http://127.0.0.1:9001
```

```bash
# with an OpenAI-compatible server: which models can see images, by name
echo '{"model_capabilities": {"*vl*": ["vision"]}}' > python/chat/config.json
```

## Deploy to Google Cloud Run

In short:

1. Create a Google Cloud project with Firestore and, for attached images, a Cloud Storage bucket.
   Create the Firestore indexes that `firestore.indexes.json` lists: without them the list of chats
   works, but reads all of a person's chats each time.
2. Create a Google OAuth client for the sign-in.
3. Put the secrets in Secret Manager: the OAuth client, the list of allowed email addresses, the
   gateway key, the key that hides whose data is whose, and optionally the Serper key.
4. Give Cloud Run a way to reach your gateway. The deployment here runs Tailscale beside the app
   for that.
5. Create a Cloud Build trigger for `cloudbuild.yaml`, and set your own values on it. The project,
   region, tag and addresses under `substitutions` in the file are examples, and the trigger's
   values win over them. `_GCS_BUCKET` and `_OWNERS` are empty there: your bucket, and the email
   addresses of the owners. `_STORED_IN` is where the Account page says the chats are saved (the app
   gets it as `AIUI_STORED_IN`); empty, it says "Google Cloud".
6. In the first step of `cloudbuild.yaml`, change `dir: 'aiui'` to `dir: '.'`, because here the app
   is at the top of the repository. Then run the trigger.

A step-by-step guide is still to be written.

## Tests

```bash
pip install pytest pyyaml
python -m pytest python/tests
```

Everything the tests talk to is a fake. If you have model servers running, tell the tests which
addresses and ports they must never reach, and a test that tries fails and names the address:

```bash
cp python/tests/live_guard.example python/tests/live_guard.local
```

Then put your own in `live_guard.local`, one a line. Git ignores that file. A list kept elsewhere
can be named in `AIUI_LIVE_GUARD`.

## Licence

[MIT](LICENSE). The fonts in `python/static/fonts` have their own, the SIL Open Font License
(`OFL.txt` beside them).
