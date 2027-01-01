// Run with node --test tests/test_extension_import.cjs
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const popup = fs.readFileSync(path.join(__dirname, "../src/muse2api/web/extension/popup.js"), "utf8");

async function run(label, accounts, approve = true, fail = "") {
  const fields = { base: { value: "https://gateway.test" }, key: { value: "test" }, label: { value: label } };
  const calls = [];
  const context = vm.createContext({
    URL, navigator: {}, localStorage: {},
    document: {
      documentElement: {},
      getElementById: id => fields[id] ??= { addEventListener() {} },
    },
    chrome: {
      storage: { local: { get: async () => ({}), set() {} } },
      cookies: { getAll: async () => ["hatch_sess", "hatch_native_auth_device"].map(
        name => ({ name, domain: "muse.ai", value: "fresh", expirationDate: 123 })) },
      permissions: { request: async () => true },
    },
    confirm: () => approve,
    fetch: async (url, { method = "GET", body }) => {
      calls.push({ method, url, body: body && JSON.parse(body) });
      return { ok: method !== fail, status: method === fail ? 403 : 200,
        json: async () => ({ data: accounts }), text: async () => "{}" };
    },
  });
  await vm.runInContext(popup, context);
  await context.run();
  return calls;
}

const account = { label: "main", id: "acc_1" };
const methods = calls => calls.map(c => c.method);

test("confirmed replacement sends only session fields to the original ID", async () => {
  const calls = await run("main", [account]);
  assert.deepEqual(methods(calls), ["GET", "PATCH"]);
  assert.equal(calls[1].url, "https://gateway.test/admin/accounts/acc_1");
  assert.deepEqual(calls[1].body, {
    cookies: { hatch_sess: "fresh", hatch_native_auth_device: "fresh" },
    cookie_expires: { hatch_sess: 123, hatch_native_auth_device: 123 },
  });
});

test("blank and unmatched labels retain create behavior", async () => {
  assert.deepEqual(methods(await run("", [account])), ["POST"]);
  assert.deepEqual(methods(await run("Main", [account])), ["GET", "POST"]);
});

test("cancel, ambiguous labels and errors never fall back to creation", async () => {
  assert.deepEqual(methods(await run("main", [account], false)), ["GET"]);
  assert.deepEqual(methods(await run("main", [account, account])), ["GET"]);
  assert.deepEqual(methods(await run("main", [], true, "GET")), ["GET"]);
  assert.deepEqual(methods(await run("main", [account], true, "PATCH")), ["GET", "PATCH"]);
});
