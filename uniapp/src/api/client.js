// uniapp/src/api/client.js
export class UnauthorizedError extends Error {
  constructor(m = "未认证") { super(m); this.name = "UnauthorizedError"; }
}
export class PasswordExpiredError extends Error {
  constructor(m = "密码已过期") { super(m); this.name = "PasswordExpiredError"; }
}
export class BizError extends Error {
  constructor(message, code) { super(message); this.name = "BizError"; this.code = code; }
}

function defaultAdapter() {
  const u = globalThis.uni;
  if (u?.request) return {
    request: (cfg) => u.request(cfg),
    upload: (cfg) => u.uploadFile(cfg),
  };
  return {
    async request(cfg) {
      const r = await fetch(cfg.url, {
        method: cfg.method,
        headers: cfg.header,
        body: cfg.data == null ? undefined : (typeof cfg.data === "string" ? cfg.data : JSON.stringify(cfg.data)),
      });
      return { statusCode: r.status, data: await r.json().catch(() => ({})) };
    },
    upload() { throw new Error("环境无上传实现"); },
  };
}

// uni.request 传输层失败时 reject 的是 {errMsg:"request:fail ..."}，没有 message，
// 页面 catch 到就把 err 写成 undefined —— 用户看到的就是一片空白且没有原因。
function netError(e) {
  return new Error((e && (e.message || e.errMsg)) || "网络请求失败");
}

const GET_TIMEOUT_MS = 20000;
const RETRY_DELAY_MS = 800;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// App 端（Android JS 核心）没有 URLSearchParams 全局，且调用方普遍传默认空对象，
// 因此自己拼 query：空对象要得到 ""，undefined/null 一律跳过。
function toQuery(query) {
  const parts = [];
  for (const k of Object.keys(query)) {
    const v = query[k];
    if (v === undefined || v === null) continue;
    parts.push(`${encodeURIComponent(k)}=${encodeURIComponent(v)}`);
  }
  return parts.length ? `?${parts.join("&")}` : "";
}

function handle({ statusCode, data }, { onUnauthorized }) {
  if (statusCode === 401) { onUnauthorized?.(); throw new UnauthorizedError(data?.message); }
  if (statusCode === 428) throw new PasswordExpiredError(data?.message);
  if (statusCode >= 400) throw new BizError(data?.message || `HTTP ${statusCode}`, data?.code);
  // App 端拿到 gzip/br 或 HTML 错误页时，uni.request 会把响应原样给回字符串，
  // 而 statusCode 还是 200——不拦就在这里静默变成「空白页 + 没有报错」。
  if (typeof data === "string") {
    try { data = JSON.parse(data); }
    catch { throw new BizError(`响应不是 JSON（${data.slice(0, 60)}）`, -1); }
  }
  if (data && typeof data === "object" && "code" in data) {
    if (data.code !== 0) throw new BizError(data.message || "请求失败", data.code);
    return data.data;
  }
  return data;
}

export function createClient({ adapter, getToken, getRefreshToken, onTokenRefreshed, onUnauthorized, baseUrl = "" } = {}) {
  const ad = adapter || defaultAdapter();
  let refreshing = null;        // 并发 401 共用同一次续期（见 refreshOnce）

  /**
   * 用 refresh_token 换一份新 access。成功返回令牌对，任何失败都返回 null 让调用方走老路。
   *
   * 为什么要共用一个 promise：服务端每次刷新都会**轮换** refresh_token，同一页几个请求各自
   * 去刷就是各自拿着旧令牌互相作废；实测持仓页一次进 3 条请求。
   * 走 ad.request 而不是本客户端的 request，否则 401 会自己递归。
   */
  async function refreshOnce() {
    const rt = getRefreshToken ? getRefreshToken() : "";
    if (!rt) return null;
    if (!refreshing) {
      refreshing = (async () => {
        try {
          const res = await ad.request({
            url: `${baseUrl}/api/v1/auth/refresh`, method: "POST", data: { refresh_token: rt },
            timeout: GET_TIMEOUT_MS, header: { "Content-Type": "application/json" },
          });
          const data = typeof res.data === "string" ? JSON.parse(res.data) : res.data;
          const tokens = data?.data;
          if (res.statusCode !== 200 || !tokens?.access_token) return null;
          onTokenRefreshed?.(tokens);
          return tokens;
        } catch {
          // **网络失败 ≠ 会话失效**。返回这个标记让调用方抛网络错误、保留本地 token；
          // 绝不能静默回到 handle(401) → onUnauthorized → clearSession。
          // 隧道抖动 / 冷启动 DNS 还没通时，一开 App 就被清登录态就是这么来的。
          return { __networkError: true };
        } finally {
          refreshing = null;
        }
      })();
    }
    return refreshing;
  }

  return {
    async request(method, path, { query, body, header, silentUnauthorized } = {}) {
      const qs = query ? toQuery(query) : "";
      const url = `${baseUrl}${path}${qs}`;
      // 登录接口自己的 401 是「用户名或密码错误」，不是「会话失效」。走全局处理会
      // clearSession + reLaunch 回登录页，把刚写上去的错误提示连同表单一起冲掉，
      // 用户看到的就是「点了登录，页面闪一下又空了」。
      const auth = silentUnauthorized ? null : onUnauthorized;
      const cfgFor = (token) => ({
        url,
        method,
        data: body,
        // 统一 20 秒。以前按接口放宽过（榜内名次给到 60 秒），那次是因为引擎会在请求里
        // 现算全票池因子；现在引擎对没算好的当日榜单直接回「未就绪 + 后台预热」，
        // 没有任何一条读接口需要等计算，所以这个参数整体删掉了。
        timeout: GET_TIMEOUT_MS,
        header: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}), ...header },
      });
      // 公网隧道（Cloudflare 边缘 + 移动网络）首包能到 1.5s 以上，偶发一次失败就让页面
      // 停在「暂无记录」再也翻不过来，所以 GET 补一次重试；POST 不重试（选股会重复建任务）。
      const send = async (cfg) => {
        if (method.toUpperCase() !== "GET") {
          try { return await ad.request(cfg); } catch (e) { throw netError(e); }
        }
        let res;
        try {
          res = await ad.request(cfg);
        } catch (e) {
          await sleep(RETRY_DELAY_MS);
          try { res = await ad.request(cfg); } catch (e2) { throw netError(e2); }
        }
        return res;
      };
      let res = await send(cfgFor(getToken ? getToken() : ""));
      // access 令牌只有 30 分钟，而 App 以前从不调 /auth/refresh —— 半小时就被踢回登录页
      // 重输密码和验证码。这里补上：能续就续，续完**只重放一次**，还不行就按老路报未认证。
      if (res.statusCode === 401 && !silentUnauthorized && getRefreshToken) {
        const tokens = await refreshOnce();
        if (tokens?.__networkError) throw new Error("网络不可用，已保留登录状态，请稍后重试");
        if (tokens) res = await send(cfgFor(tokens.access_token));
      }
      return handle(res, { onUnauthorized: auth });
    },
    async upload(path, { filePath, file, name = "file", formData = {}, query, header = {} } = {}) {
      const qs = query ? toQuery(query) : "";
      const cfgFor = (token) => ({
        url: `${baseUrl}${path}${qs}`,
        // App 端只能给 filePath 字符串；H5 端 uni.uploadFile 单给 file 会直接 reject "file error"
        // （它只认 filePath 或 files:[{name,file}]），所以 File 必须走 files 数组。
        ...(filePath ? { filePath } : {}), ...(file ? { files: [{ name, file }] } : {}),
        name, formData,
        header: { ...(token ? { Authorization: `Bearer ${token}` } : {}), ...header },
      });
      const sendUpload = async (cfg) => {
        try { return await ad.upload(cfg); } catch (e) { throw netError(e); }
      };
      // 上传以前完全没有续期分支：隔半小时传交割单，access 一过期就被 401 清会话踢回登录页。
      let res = await sendUpload(cfgFor(getToken ? getToken() : ""));
      if (res.statusCode === 401 && getRefreshToken) {
        const tokens = await refreshOnce();
        if (tokens?.__networkError) throw new Error("网络不可用，已保留登录状态，请稍后重试");
        if (tokens) res = await sendUpload(cfgFor(tokens.access_token));
      }
      let data = res.data;
      if (typeof data === "string") { try { data = JSON.parse(data); } catch { /* 透传 */ } }
      return handle({ statusCode: res.statusCode, data }, { onUnauthorized });
    },
    get(p, o) { return this.request("GET", p, o); },
    post(p, o) { return this.request("POST", p, o); },
    put(p, o) { return this.request("PUT", p, o); },
    del(p, o) { return this.request("DELETE", p, o); },
  };
}
