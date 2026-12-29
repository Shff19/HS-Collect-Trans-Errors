import assert from "node:assert/strict";
import { once } from "node:events";
import path from "node:path";
import test from "node:test";
import { createApp, partitionCases } from "./routes";
import { resolveActiveQuickModel } from "./quickCollect";
import type { EvidenceItem } from "./store";

test("loopback demo distinguishes its storage, requires a token and cannot simulate a model probe", async (t) => {
  const server = createApp(path.resolve("web")).listen(0, "127.0.0.1");
  t.after(() => { server.close(); });
  await once(server, "listening");
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  const origin = `http://127.0.0.1:${address.port}`;
  const url = `${origin}/api/bootstrap`;
  const resp = await fetch(url);
  assert.equal(resp.headers.get("cache-control"), "no-store");
  const boot = await resp.json();
  assert.equal(boot.storage, "memory");
  assert.equal((await fetch(url, {headers: {origin: "https://example.test"}})).status, 403);
  const request = (suffix: string, data: unknown, token: string = boot.token) =>
    fetch(`${origin}/api/settings${suffix}`, {
      method: suffix ? "POST" : "PUT",
      headers: {origin, "X-TE-Token": token, "Content-Type": "application/json"},
      body: JSON.stringify(data),
    });
  const config = {model: "local-test", api_key: "temporary-fixture", base_url: "https://model.example.test/v1"};
  assert.equal((await request("", config, "missing")).status, 403);
  const saved = await request("", config);
  assert.equal(saved.status, 200);
  assert.doesNotMatch(await saved.text(), /temporary-fixture/);
  assert.equal((await request("", {base_url: "https://other.example.test/v1"})).status, 400);
  assert.equal((await request("", {...config, base_url: "https://example.test/v1?key=test"})).status, 400);
  const probe = await request("/test", config);
  assert.equal(probe.status, 400);
  assert.match((await probe.json()).detail, /未验证/);
  assert.equal((await request("/models", config)).status, 400);
});

test("custom models do not silently switch providers or send gateway credentials to Google", () => {
  const settings = {model:"gemini-test", base_url:"https://gateway.example.test/v1", key_env:"", secret:"demo"};
  assert.equal(resolveActiveQuickModel(settings).provider, "openai_compat");
  const unset = resolveActiveQuickModel({...settings, model:"custom", secret:""});
  assert.equal(unset.ready, false);
  assert.equal(unset.model, "custom");
});

test("a held-out document reserves linked sources and repeated originals transitively", () => {
  const row = (source_text: string, id: string, holdout = false) => ({
    source_text, holdout, source_url: `https://example.test/${id}`,
    evidence: [{article_id:id, url:"", content_hash:""} as EvidenceItem],
  });
  const a = row("One", "a"), b = row("Two", "a"), c = row("Two", "c", true), d = row("Other", "d");
  assert.deepEqual(partitionCases([a,b,c,d]), {trainRows:[d], testRows:[a,b,c]});
  assert.deepEqual(partitionCases([d,c,b,a]), {trainRows:[d], testRows:[c,b,a]});
});
