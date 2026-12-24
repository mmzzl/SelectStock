import test from "node:test";
import assert from "node:assert/strict";
import { resolveRoute, TAB_PATHS } from "../src/logic/guard.js";

test("未登录访问任一 Tab → 登录页", () => {
  for (const tab of TAB_PATHS) {
    assert.deepEqual(resolveRoute({ path: tab, loggedIn: false }), { redirect: "pages/login/index" });
  }
});

test("已登录访问登录页 → 默认首 Tab（持仓）", () => {
  assert.deepEqual(resolveRoute({ path: "pages/login/index", loggedIn: true }), { redirect: "pages/holdings/index" });
});

test("已登录访问 Tab → 放行", () => {
  assert.deepEqual(resolveRoute({ path: "pages/diag/index", loggedIn: true }), { ok: true });
});

test("密码过期(428) → 强制改密页，拦截优先", () => {
  assert.deepEqual(resolveRoute({ path: "pages/holdings/index", loggedIn: true, passwordExpired: true }),
    { redirect: "pages/mine/password" });
});

test("未知路径 → 404 兜底回首 Tab", () => {
  assert.deepEqual(resolveRoute({ path: "pages/unknown/x", loggedIn: true }), { redirect: "pages/holdings/index" });
});

test("冷启动页面栈为空：已登录回首 Tab，未登录去登录页", () => {
  // onLaunch 早于页面栈建立，getCurrentPages() 返回 [] ⇒ path 是空串。
  // pages.json 的 pages[0] 是登录页，旧 App.vue 在这种状态下已登录时什么也不做，
  // 用户每次杀进程重开都盯着登录页，以为掉登录了。
  assert.deepEqual(resolveRoute({ path: "", loggedIn: true }), { redirect: "pages/holdings/index" });
  assert.deepEqual(resolveRoute({ path: "", loggedIn: false }), { redirect: "pages/login/index" });
});