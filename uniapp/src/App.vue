<!-- uniapp/src/App.vue —— 冷启动会话恢复 + 路由守卫（逻辑见 logic/guard.js）+ H5 启动版本检查（U11） -->
<script>
import { loadSession, guard } from "./store/session.js";
import { TAB_PATHS } from "./logic/guard.js";
import { useClient } from "./composables/useClient.js";
import { checkUpdate } from "./logic/version.js";

// tabBar 页必须走 switchTab；reLaunch 在 App 端跳 tabBar 会丢掉 tab 栈，
// 表现是「进去了但底栏不高亮 / 再切页报页面不存在」。
function goto(path) {
  const u = globalThis.uni;
  if (!u) return;
  const url = `/${path}`;
  if (TAB_PATHS.includes(path)) u.switchTab?.({ url });
  else u.reLaunch?.({ url });
}

function h5VersionCheck() {
  // App 端没有 window。以前这里没做平台判断，冷启动第一个请求就是带 token 的
  // /api/app/latest；一旦那时 token 过期或隧道抖动，401 会触发 onUnauthorized
  // → clearSession + reLaunch 登录页，用户看到的就是「一开 App 就要重新登录」。
  // H5 才需要版本检查，App 端干脆一个请求都不发。
  if (typeof window === "undefined" || !window.location) return;
  const local = Number(import.meta.env.VITE_H5_VER_CODE || 100);   // 构建注入，缺省随 manifest
  useClient().upgrade.latest({ platform: "h5", version_code: local })
    .then((info) => {
      const u = checkUpdate({ local, remote: info?.latest });   // 后端返回 {has_update, latest}
      if (u.hasUpdate) {
        uni.showModal({ title: "版本更新", content: u.latest?.release_notes || "发现新版本",
          confirmText: "刷新", success: (o) => { if (o.confirm) uni.reLaunch({ url: "/pages/holdings/index" }); } });
      }
    }).catch(() => {});
}

export default {
  onLaunch() {
    // 进程被杀后重开，内存里的 token 已经没了，必须从磁盘读回来。
    // session.js 早就写了 setStorageSync/getStorageSync，缺的是这一步显式恢复 +
    // 下面「已登录但启动页是登录页」的跳转。
    loadSession();
    const pages = typeof getCurrentPages === "function" ? (getCurrentPages() || []) : [];
    const cur = pages.length ? pages[pages.length - 1].route : "";

    // pages.json 的 pages[0] 就是登录页，所以冷启动**必然**先落在登录页。
    // 旧逻辑只写了「未登录 → 跳登录」，已登录时什么都不做，用户每次杀进程重开
    // 都盯着登录页，以为掉登录了（2026-10-30 那次提交的说明里留了这条没修）。
    // guard() 统一处理：已登录 + 登录页/空栈 → 持仓首页；未登录 → 登录页。
    const route = guard(cur);
    if (route.redirect) goto(route.redirect);
    h5VersionCheck();
  },
};
</script>
<template><view /></template>
<style>
@import "./styles/common.css";
</style>
