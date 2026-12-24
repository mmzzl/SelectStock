// uniapp/tests/client.test.js —— 注入假适配器，验证 token/401/428/解包/raw/上传
import test from "node:test";
import assert from "node:assert/strict";
import { createClient, UnauthorizedError, PasswordExpiredError, BizError } from "../src/api/client.js";

function fakeAdapter() {
  const calls = [];
  return {
    calls,
    request(cfg) { calls.push(cfg); return Promise.resolve(this._next); },
    upload(cfg) { calls.push({ upload: true, ...cfg }); return Promise.resolve(this._next); },
    _next: { statusCode: 200, data: { code: 0, data: { items: [] }, message: "ok" } },
  };
}

test("成功：解包 data 并携带 Bearer", async () => {
  const a = fakeAdapter();
  const c = createClient({ adapter: a, getToken: () => "T1" });
  const out = await c.get("/api/v1/holdings", { query: { page: 1 } });
  assert.deepEqual(out, { items: [] });
  assert.equal(a.calls[0].header.Authorization, "Bearer T1");
  assert.match(a.calls[0].url, /\/api\/v1\/holdings\?page=1/);
});

test("401：清会话并抛 UnauthorizedError", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 401, data: { code: 401, message: "未认证" } };
  let cleared = false;
  const c = createClient({ adapter: a, getToken: () => "T1", onUnauthorized: () => { cleared = true; } });
  await assert.rejects(() => c.get("/api/v1/holdings"), (e) => e.name === "UnauthorizedError");
  assert.equal(cleared, true);
  assert.ok(UnauthorizedError);
});

test("401：登录接口走 silentUnauthorized，不触发清会话跳转", async () => {
  // 登录返回 401 是「用户名或密码错误」。走全局处理会 reLaunch 回登录页，
  // 把错误提示连同表单一起冲掉，用户看到的就是「点了登录，页面闪一下又空了」。
  const a = fakeAdapter();
  a._next = { statusCode: 401, data: { code: 401, message: "用户名或密码错误" } };
  let cleared = false;
  const c = createClient({ adapter: a, getToken: () => "", onUnauthorized: () => { cleared = true; } });
  await assert.rejects(
    () => c.post("/api/v1/auth/login", { body: { username: "admin", password: "x" }, silentUnauthorized: true }),
    (e) => e.name === "UnauthorizedError" && e.message === "用户名或密码错误",
  );
  assert.equal(cleared, false);
});

test("428：抛 PasswordExpiredError（跳改密）", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 428, data: { code: 428, message: "密码已过期" } };
  const c = createClient({ adapter: a, getToken: () => "T1" });
  await assert.rejects(() => c.get("/api/v1/holdings"), (e) => e.name === "PasswordExpiredError");
  assert.ok(PasswordExpiredError);
});

test("业务失败 code!=0：抛 BizError 带 message", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 200, data: { code: 400, message: "持仓上限 200" } };
  const c = createClient({ adapter: a, getToken: () => "T1" });
  await assert.rejects(() => c.post("/api/v1/trades/import/commit", { body: {} }),
    (e) => e.name === "BizError" && /200/.test(e.message));
  assert.ok(BizError);
});

test("raw 文本（粘贴交割单）：字符串 body 原样透传 + text/plain", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 200, data: { code: 0, data: { total: 0, errors: [] }, message: "" } };
  const c = createClient({ adapter: a, getToken: () => "T1" });
  await c.request("POST", "/api/v1/trades/import/preview",
    { body: "成交日期,证券代码\n2026-09-01,600519", header: { "Content-Type": "text/plain" } });
  assert.equal(a.calls[0].data, "成交日期,证券代码\n2026-09-01,600519"); // 未 JSON.stringify
  assert.equal(a.calls[0].header["Content-Type"], "text/plain");
});

test("上传：multipart 走 adapter.upload 并携带 token，解包 data", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 200, data: { code: 0, data: { total: 2, errors: [] }, message: "" } };
  const c = createClient({ adapter: a, getToken: () => "T1" });
  const out = await c.upload("/api/v1/trades/import/preview", { filePath: "/tmp/a.csv", name: "file" });
  const call = a.calls[0];
  assert.ok(call.upload);
  assert.equal(call.url, "/api/v1/trades/import/preview");
  assert.equal(call.header.Authorization, "Bearer T1");
  assert.deepEqual(out, { total: 2, errors: [] });
});

test("上传返回字符串 body：JSON.parse 后解包", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 200, data: '{"code":0,"data":{"url":"/u/x.apk"},"message":""}' };
  const c = createClient({ adapter: a, getToken: () => "" });
  const out = await c.upload("/api/v1/upgrade/packages/upload", { filePath: "/tmp/x.apk" });
  assert.deepEqual(out, { url: "/u/x.apk" });
});

// ---------------------------------------------------------------------------
// token 自动续期（服务端 access 30 分钟过期，refresh 7 天且每次轮换）
// 成因：App 把 refresh_token 存进 storage 后从来没调过 /api/v1/auth/refresh，
// 所以半小时一到就被踢回登录页重新输密码 + 验证码。
// ---------------------------------------------------------------------------
const REFRESH_OK = {
  statusCode: 200,
  data: { code: 0, message: "刷新成功", data: { access_token: "T2", token_type: "bearer", refresh_token: "R2" } },
};
const UNAUTH = { statusCode: 401, data: { code: 401, message: "未认证" } };
const HOLDINGS_OK = { statusCode: 200, data: { code: 0, data: { items: [{ code: "600519" }] }, message: "ok" } };

function scriptedAdapter(responder) {
  const calls = [];
  return {
    calls,
    request(cfg) { calls.push(cfg); return Promise.resolve(responder(cfg, calls)); },
    upload(cfg) { calls.push(cfg); return Promise.resolve({ statusCode: 200, data: { code: 0, data: {} } }); },
  };
}
const isRefresh = (cfg) => cfg.url.endsWith("/api/v1/auth/refresh");

test("续期：401 时先换新 token 再重放，不该把用户踢回登录页", async () => {
  let cleared = false;
  let refreshed = null;
  const a = scriptedAdapter((cfg, calls) => {
    if (isRefresh(cfg)) return REFRESH_OK;
    return calls.filter((c) => !isRefresh(c)).length === 1 ? UNAUTH : HOLDINGS_OK;
  });
  const c = createClient({
    adapter: a, baseUrl: "", getToken: () => "T1", getRefreshToken: () => "R1",
    onTokenRefreshed: (t) => { refreshed = t; }, onUnauthorized: () => { cleared = true; },
  });
  assert.deepEqual(await c.get("/api/v1/holdings"), { items: [{ code: "600519" }] });
  assert.equal(cleared, false, "续期成功就不该清会话跳登录页");
  const rc = a.calls.find(isRefresh);
  assert.equal(rc.method, "POST");
  assert.deepEqual(rc.data, { refresh_token: "R1" });
  assert.equal(a.calls.at(-1).header.Authorization, "Bearer T2", "重放必须用新 token");
  assert.equal(refreshed.refresh_token, "R2", "轮换出来的新 refresh 要交回调用方存着");
});

test("续期：并发两个 401 只刷一次，两边都用新 token 重放", async () => {
  const a = scriptedAdapter((cfg) => (isRefresh(cfg) ? REFRESH_OK
    : cfg.header.Authorization === "Bearer T2" ? HOLDINGS_OK : UNAUTH));
  let refreshCount = 0;
  const counting = {
    calls: a.calls,
    request(cfg) { if (isRefresh(cfg)) refreshCount += 1; return a.request(cfg); },
    upload: a.upload,
  };
  const c = createClient({ adapter: counting, getToken: () => "T1", getRefreshToken: () => "R1" });
  const [x, y] = await Promise.all([c.get("/api/v1/holdings"), c.get("/api/v1/holdings/pnl")]);
  assert.equal(refreshCount, 1, "refresh 每次调用都会轮换 refresh_token，同时发两份是自己打自己");
  assert.deepEqual(x, y);
});

test("续期失败才清会话：refresh 也 401 ⇒ 抛 UnauthorizedError 且不重放", async () => {
  let cleared = false;
  const a = scriptedAdapter((cfg) => (isRefresh(cfg) ? UNAUTH : UNAUTH));
  const c = createClient({
    adapter: a, getToken: () => "T1", getRefreshToken: () => "R-已过期",
    onUnauthorized: () => { cleared = true; },
  });
  await assert.rejects(() => c.get("/api/v1/holdings"), (e) => e.name === "UnauthorizedError");
  assert.equal(cleared, true);
  assert.equal(a.calls.filter((cfg) => !isRefresh(cfg)).length, 1, "续期没成功就不该再打业务接口");
});

test("续期遇网络故障：保留登录态、不清会话、不重放业务接口", async () => {
  // 隧道抖动 / 冷启动 DNS 未通时，refresh 请求会 reject。旧实现 catch 后返回 null，
  // 于是继续走 handle(401) → onUnauthorized → clearSession，一开 App 就被清登录态。
  let cleared = false;
  const a = {
    calls: [],
    request(cfg) {
      this.calls.push(cfg);
      return isRefresh(cfg) ? Promise.reject({ errMsg: "request:fail dns" }) : Promise.resolve(UNAUTH);
    },
  };
  const c = createClient({
    adapter: a, getToken: () => "T1", getRefreshToken: () => "R1",
    onUnauthorized: () => { cleared = true; },
  });
  await assert.rejects(() => c.get("/api/v1/holdings"), (e) => /网络不可用/.test(e.message));
  assert.equal(cleared, false, "网络问题不是会话失效，绝不能清 token");
  assert.equal(a.calls.filter((cfg) => !isRefresh(cfg)).length, 1, "没拿到新 token 就不该重放");
});

test("上传 401：先续期再用新 token 重放，不清会话", async () => {
  let cleared = false;
  const a = {
    calls: [],
    request(cfg) { this.calls.push(cfg); return Promise.resolve(REFRESH_OK); },
    upload(cfg) {
      this.calls.push(cfg);
      return Promise.resolve(cfg.header.Authorization === "Bearer T2"
        ? { statusCode: 200, data: { code: 0, data: { total: 1 } } }
        : UNAUTH);
    },
  };
  const c = createClient({
    adapter: a, getToken: () => "T1", getRefreshToken: () => "R1",
    onUnauthorized: () => { cleared = true; },
  });
  const out = await c.upload("/api/v1/trades/import/preview", { filePath: "/tmp/a.csv" });
  assert.deepEqual(out, { total: 1 });
  assert.equal(cleared, false);
  assert.equal(a.calls.filter((cfg) => cfg.url && isRefresh(cfg)).length, 1);
  assert.equal(a.calls.at(-1).header.Authorization, "Bearer T2");
});

test("没存 refresh_token 时行为不变：一条额外请求都不发", async () => {
  let cleared = false;
  const a = scriptedAdapter(() => UNAUTH);
  const c = createClient({ adapter: a, getToken: () => "T1", getRefreshToken: () => "",
    onUnauthorized: () => { cleared = true; } });
  await assert.rejects(() => c.get("/api/v1/holdings"), (e) => e.name === "UnauthorizedError");
  assert.equal(a.calls.length, 1);
  assert.equal(cleared, true);
});

test("重放只试一次：续期后仍然 401 就认，不能无限循环", async () => {
  const a = scriptedAdapter((cfg) => (isRefresh(cfg) ? REFRESH_OK : UNAUTH));
  const c = createClient({ adapter: a, getToken: () => "T1", getRefreshToken: () => "R1" });
  await assert.rejects(() => c.get("/api/v1/holdings"), (e) => e.name === "UnauthorizedError");
  assert.equal(a.calls.filter((cfg) => !isRefresh(cfg)).length, 2, "原始一次 + 重放一次，到此为止");
  assert.equal(a.calls.filter(isRefresh).length, 1);
});

test("领域 API 路径映射（契约消费）", async () => {
  const a = fakeAdapter();
  const c = createClient({ adapter: a, getToken: () => "T" });
  const { holdingsApi } = await import("../src/api/holdings.js");
  const { tradesApi } = await import("../src/api/trades.js");
  const { selectionApi } = await import("../src/api/selection.js");
  const { messagesApi } = await import("../src/api/messages.js");
  const { upgradeApi } = await import("../src/api/upgrade.js");
  await holdingsApi(c).pnl({ natural_day: "2026-09-20" });
  assert.equal(a.calls[0].url, "/api/v1/holdings/pnl?natural_day=2026-09-20");
  await tradesApi(c).previewText("x");
  assert.equal(a.calls[1].url, "/api/v1/trades/import/preview");
  await selectionApi(c).run(["trend_rebound"]);
  assert.deepEqual(JSON.parse(JSON.stringify(a.calls[2].data)), { strategies: ["trend_rebound"] });
  await messagesApi(c).markAllRead();
  assert.equal(a.calls[3].method, "PUT");
  assert.equal(a.calls[3].url, "/api/v1/messages/read_all");
  await upgradeApi(c).latest({ platform: "h5", version_code: 1 });
  assert.equal(a.calls[4].url, "/api/app/latest?platform=h5&version_code=1");
  const { diagApi } = await import("../src/api/diag.js");
  await diagApi(c).run();
  assert.equal(a.calls[5].method, "POST");
  assert.equal(a.calls[5].url, "/api/v1/diag/run");
  await diagApi(c).detail("r1");
  assert.equal(a.calls[6].url, "/api/v1/diag/runs/r1");
});
test("App 端缺 URLSearchParams：空 query 不拼 ?，值自己编码", async () => {
  const a = fakeAdapter();
  const saved = globalThis.URLSearchParams;
  delete globalThis.URLSearchParams; // Android JS 核心没有该全局
  try {
    const { holdingsApi } = await import("../src/api/holdings.js");
    const api = holdingsApi(createClient({ adapter: a, getToken: () => "T" }));
    await api.list();
    assert.equal(a.calls[0].url, "/api/v1/holdings");
    await api.pnl({ natural_day: "2026-09-20", note: "a b&c", skip: undefined });
    assert.equal(a.calls[1].url, "/api/v1/holdings/pnl?natural_day=2026-09-20&note=a%20b%26c");
  } finally {
    globalThis.URLSearchParams = saved;
  }
});

test("加密 PDF 上传：password 进 formData，H5 传 File / App 传路径", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 200, data: { code: 0, data: { valid: 0 }, message: "" } };
  const c = createClient({ adapter: a, getToken: () => "T" });
  const { tradesApi } = await import("../src/api/trades.js");
  await tradesApi(c).previewFile("/tmp/1759424000000", "file", "138016");
  assert.equal(a.calls[0].filePath, "/tmp/1759424000000");
  assert.deepEqual(a.calls[0].formData, { password: "138016" });
  const f = new Blob(["x"]);
  await tradesApi(c).previewFile(f, "file", "");
  assert.deepEqual(a.calls[1].files, [{ name: "file", file: f }]);   // H5 只认 files 数组
  assert.equal(a.calls[1].filePath, undefined);
  assert.deepEqual(a.calls[1].formData, {});   // 空密码不占字段
});

test("App 上传诊断串：probe 随 multipart 上去；base64 通道走 JSON", async () => {
  const a = fakeAdapter();
  a._next = { statusCode: 200, data: { code: 0, data: { valid: 1 }, message: "" } };
  const c = createClient({ adapter: a, getToken: () => "T" });
  const { tradesApi } = await import("../src/api/trades.js");
  await tradesApi(c).previewFile("_doc/1_deal.pdf", "file", "138016", "通道=multipart(copied-to-_doc)");
  assert.deepEqual(a.calls[0].formData, { password: "138016", probe: "通道=multipart(copied-to-_doc)" });
  await tradesApi(c).previewFile("_doc/1_deal.pdf", "file", "", "diag");
  assert.deepEqual(a.calls[1].formData, { probe: "diag" });          // 无密码时只有诊断串
  const out = await tradesApi(c).previewBase64("JVBERg==", "电子对账单.pdf", "138016", "通道=base64");
  assert.deepEqual(out, { valid: 1 });
  assert.equal(a.calls[2].url, "/api/v1/trades/import/preview");
  assert.equal(a.calls[2].method, "POST");
  assert.equal(a.calls[2].header["Content-Type"], "application/json");
  assert.deepEqual(a.calls[2].data, { file_b64: "JVBERg==", filename: "电子对账单.pdf",
                                      password: "138016", probe: "通道=base64" });
});

test("超时统一 20 秒：按次放宽的参数已经删掉了", async () => {
  const a = fakeAdapter();
  const c = createClient({ adapter: a, getToken: () => "T1" });
  await c.get("/api/v1/holdings");
  assert.equal(a.calls[0].timeout, 20000);
  // 传了也不生效：唯一需要放宽的 rank 接口已经改成「没算好就立即回未就绪」，
  // 读接口里不再有任何一条要等引擎计算。留着这个参数只会让人以为还能等下去。
  await c.get("/api/v1/backtest/run", { timeout: 60000 });
  assert.equal(a.calls[1].timeout, 20000);
  assert.match(a.calls[1].url, /\/api\/v1\/backtest\/run/);
});

test("榜内名次查询：走 rank 路由、用默认 20 秒（引擎不再在请求里等打分）", async () => {
  const { selectionApi } = await import("../src/api/selection.js");
  const seen = [];
  const fake = { get: (p, o) => { seen.push([p, o]); return Promise.resolve({ supported: true, ready: false, items: [] }); } };
  const out = await selectionApi(fake).rank({ codes: "600000,510300" });
  // 曾经按次放宽到 60 秒，因为冷缓存要在请求里现算全池因子（实测 34.5 秒/299 只）。
  // 2026-10-18 放开全市场那批把那条路改成了「未就绪立刻返回 + 后台预热」，这个前提没了。
  assert.deepEqual(seen, [["/api/v1/selection/rank", { query: { codes: "600000,510300" } }]]);
  assert.equal(out.supported, true);
  assert.equal(out.ready, false);
});
