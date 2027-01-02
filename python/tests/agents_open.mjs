// Runs the browser code in node, for test_agents_crypto.py: stdin {typed, locked, boxes:
// [{place, sealed}]}, stdout {publicKey, opened: [content or null]}, or {error}.
import { readFileSync, writeFileSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const py = new URL("..", import.meta.url);
const dir = mkdtempSync(join(tmpdir(), "aiui-agents-"));
try {
  // as loadSodium() does: the wrappers are given the address of the core
  const core = join(dir, "core.mjs"), wrappers = join(dir, "wrappers.mjs");
  writeFileSync(core, readFileSync(new URL("static/sodium/libsodium.mjs", py)));
  writeFileSync(wrappers, readFileSync(new URL("static/sodium/libsodium-wrappers.mjs", py), "utf8")
    .replace('from"libsodium"', `from"${pathToFileURL(core)}"`));
  const page = join(dir, "page.mjs");
  writeFileSync(page, readFileSync(new URL("agents_browser.js", py)));
  const { keyPair, open } = await import(pathToFileURL(page));
  const { default: sodium } = await import(pathToFileURL(wrappers));
  await sodium.ready;
  const ask = JSON.parse(readFileSync(0, "utf8"));
  try {
    const pair = await keyPair(sodium, ask.typed, ask.locked);
    console.log(JSON.stringify({
      publicKey: Buffer.from(pair.publicKey).toString("base64"),
      opened: ask.boxes.map((b) => open(sodium, pair, b.place, b.sealed)),
    }));
  } catch (e) {
    console.log(JSON.stringify({ error: String(e.name || e) }));
  }
} finally {
  rmSync(dir, { recursive: true });
}
