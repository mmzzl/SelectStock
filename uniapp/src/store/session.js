// uniapp/src/store/session.js
import { resolveRoute } from "../logic/guard.js";

const K_TOKEN = "ss_access_token";
const K_REFRESH = "ss_refresh_token";
const K_ME = "ss_me";

let memory = { token: "", refresh: "", me: null };

// App 端存储偶尔会因基座未就绪 / IO 异常抛错。写失败不能让登录流程崩掉，
// 读失败更不能当成「没登录」——那会在冷启动瞬间把用户踢回登录页。
function safeSet(k, v) {
  try { globalThis.uni?.setStorageSync?.(k, v); } catch { /* 落盘失败：内存态仍在，本次会话可用 */ }
}
function safeRemove(k) {
  try { globalThis.uni?.removeStorageSync?.(k); } catch { /* 忽略 */ }
}

export function setSession({ access_token, refresh_token, user }) {
  memory = { token: access_token || "", refresh: refresh_token || "", me: user || null };
  safeSet(K_TOKEN, memory.token);
  safeSet(K_REFRESH, memory.refresh);
  if (user) safeSet(K_ME, user);
}

/**
 * 续期只换两份令牌，user 原样保留。
 * 走 setSession 会把它按「没传 user」处理成 null ——「我的」页用户名当场变空，
 * 等于每半小时续一次期就丢一次身份。服务端 /auth/refresh 的返回里本来就没有 user。
 */
export function setTokens({ access_token, refresh_token } = {}) {
  memory = {
    ...memory,
    token: access_token || memory.token,
    refresh: refresh_token || memory.refresh,
  };
  safeSet(K_TOKEN, memory.token);
  safeSet(K_REFRESH, memory.refresh);
}

export function loadSession() {
  const u = globalThis.uni;
  if (!u?.getStorageSync) return memory;
  try {
    memory = {
      token: u.getStorageSync(K_TOKEN) || "",
      refresh: u.getStorageSync(K_REFRESH) || "",
      me: u.getStorageSync(K_ME) || null,
    };
  } catch {
    // 读失败时**保留上一次内存值**，不要把一次 IO 异常误判成「未登录」。
    // 真实场景：冷启动基座还没把 storage 挂载好，第一次 getStorageSync 抛错。
  }
  return memory;
}

export function clearSession() {
  memory = { token: "", refresh: "", me: null };
  [K_TOKEN, K_REFRESH, K_ME].forEach(safeRemove);
}

export function isLoggedIn() {
  return Boolean(loadSession().token);
}

export function guard(path, { passwordExpired = false } = {}) {
  return resolveRoute({ path, loggedIn: isLoggedIn(), passwordExpired });
}
