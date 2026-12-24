// uniapp/src/api/upgrade.js
// 版本检查是公开接口（后端 main.py M5 公开路由），不该带认证后果。
// 以前少这个开关：启动检查一旦返回 401，client 会 onUnauthorized → clearSession +
// reLaunch 登录页，用户冷启动看到的就是「又要重新登录」。
export const upgradeApi = (c) => ({
  latest: (query = {}) => c.get("/api/app/latest", { query, silentUnauthorized: true }),
  version: () => c.get("/api/app/version", { silentUnauthorized: true }),
});
