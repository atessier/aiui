# Changelog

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
