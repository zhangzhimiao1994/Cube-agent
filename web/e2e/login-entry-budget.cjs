const assert = require("node:assert/strict");
const { readFileSync, statSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");

test("the login entry keeps the initial JavaScript under 450 KiB", () => {
  const dist = process.env.AGENT_HUB_WEB_DIST || join(__dirname, "../dist");
  const html = readFileSync(join(dist, "index.html"), "utf8");
  const tags = html.match(/<script\b[^>]*>|<link\b[^>]*>/g) ?? [];
  const initialScripts = new Set();
  for (const tag of tags) {
    const reference = tag.startsWith("<script")
      ? tag.match(/\bsrc="\/(assets\/[^"]+\.js)"/)
      : tag.includes('rel="modulepreload"') && tag.match(/\bhref="\/(assets\/[^"]+\.js)"/);
    if (reference) initialScripts.add(reference[1]);
  }
  assert.ok(initialScripts.size > 0, "the built HTML must have a login script");
  const bytes = [...initialScripts].reduce((total, path) => total + statSync(join(dist, path)).size, 0);
  assert.ok(bytes < 450 * 1024, `the login entry serves ${bytes} bytes of JavaScript`);
});
