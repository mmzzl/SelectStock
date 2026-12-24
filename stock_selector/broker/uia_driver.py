#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""uiautomator2 通用操作动作封装（SelectStock ADB 执行层）。

定位
----
把 uiautomator2 的零散 API 收拢为一组**语义稳定、带留痕、可失败即停**的通用动作，
供平板自动交易执行器（docs/superpowers/specs/2026-11-02-...executor-design.md §5.1 的
``stock_selector/broker/`` 层）与每 App 的控件 recipe 复用。本模块只做「动作」，
不含任何交易规则、价格/数量计算，也不绑定具体券商 App。

设计要点
--------
1. **延迟导入 u2**：模块 import 时不要求安装 uiautomator2，也不连接设备；
   只有真正 ``connect()`` 时才校验依赖。这样服务器侧无平板/无 u2 也能 import 与单测。
2. **可注入 device**：``UIDriver(device=fake)`` 可注入任意满足 u2 接口的替身，
   单测不需要真机、不需要 adb。
3. **统一返回 OpResult**：每个动作返回结构化结果（ok / action / detail / screenshot / error / ts），
   便于落库、钉钉上报与对账；不靠「打印了什么」判断成功。
4. **失败即停（halt）**：``halt_on_failure=True`` 时任一动作失败抛 :class:`UIAHaltError`，
   对应设计的「控件找不到 / 回读不符 → 停整个执行器」，由上层捕获转halted状态。
5. **step hook**：``step_hook(result)`` 在每步后回调，用于钉钉透明、写 exec_events。
6. **每步截图留痕**：``screenshot_each_step=True`` + ``shot_dir`` 自动按序命名落盘，
   告警可附图（设计 §5.3「每步操作截图存档」）。

用法
----
    from stock_selector.broker.uia_driver import UIDriver, connect, by_text, by_rid

    d = connect()                                   # 真机；返回已连接的 UIDriver
    d = UIDriver(device=fake, shot_dir="data/exec/shots")  # 注入替身 / 自定义留痕目录

    d.app_start("com.example.stock")
    r = d.tap(by_text("买入"))                       # OpResult
    if not r.ok: ...
    d.input_text(by_rid("com.example:id/price"), "10.50")
    d.tap_xy(720, 1280)
    xml = d.dump_hierarchy(save=True)
    d.screenshot(save=True)

    # 严格模式：一次失败即抛 UIAHaltError
    strict = connect(halt_on_failure=True, step_hook=my_reporter)
"""
from __future__ import annotations

import datetime as _dt
import importlib
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

__all__ = [
    "Selector",
    "OpResult",
    "UIAHaltError",
    "UIDriver",
    "connect",
    "device_probe",
    "by_text",
    "by_text_contains",
    "by_rid",
    "by_desc",
    "by_cls",
    "by_xpath",
]


# ---------------------------------------------------------------------------
# 依赖加载：延迟到真正需要时才 import uiautomator2
# ---------------------------------------------------------------------------
def _import_u2():
    try:
        return importlib.import_module("uiautomator2")
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise RuntimeError(
            "未安装 uiautomator2。服务器侧执行：pip install uiautomator2；"
            "平板侧一次性初始化：python3 -m uiautomator2 init。"
        ) from exc


# ---------------------------------------------------------------------------
# 选择器：与 u2 的 kwargs 解耦，recipe 只描述「要找什么」，不碰 u2 细节
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Selector:
    """一个控件定位条件。字段与 uiautomator2 的 UiSelector kwargs 一一对应。

    常用：text / text_contains / resourceId / className / description / instance。
    :meth:`u2_kwargs` 过滤掉 None，转成 u2 需要的驼峰键。
    """

    text: str | None = None
    text_contains: str | None = None
    text_matches: str | None = None
    resourceId: str | None = None
    resourceIdMatches: str | None = None
    className: str | None = None
    description: str | None = None
    descriptionContains: str | None = None
    checkable: bool | None = None
    clickable: bool | None = None
    scrollable: bool | None = None
    enabled: bool | None = None
    instance: int | None = None
    index: int | None = None
    xpath: str | None = None

    def u2_kwargs(self) -> dict[str, Any]:
        # Python 蛇形字段名 → uiautomator2 的驼峰 API 名（真机必须映射，否则控件永远不命中）
        rename = {"text_contains": "textContains", "text_matches": "textMatches"}
        out: dict[str, Any] = {}
        for key, val in vars(self).items():
            if val is None:
                continue
            out[rename.get(key, key)] = val
        return out

    def describe(self) -> str:
        parts = [f"{k}={v!r}" for k, v in vars(self).items() if v is not None]
        return "{" + ", ".join(parts) + "}"


def by_text(text: str, **kw) -> Selector:
    return Selector(text=text, **kw)


def by_text_contains(text: str, **kw) -> Selector:
    return Selector(text_contains=text, **kw)


def by_rid(rid: str, **kw) -> Selector:
    """按 resource-id 定位（推荐优先于 text，抗文案改版）。"""
    return Selector(resourceId=rid, **kw)


def by_desc(desc: str, **kw) -> Selector:
    return Selector(description=desc, **kw)


def by_cls(cls: str, **kw) -> Selector:
    return Selector(className=cls, **kw)


def by_xpath(xpath: str) -> Selector:
    """XPath 定位（u2 的 ``d.xpath(...)`` 走独立路径，见 UIDriver._resolve）。"""
    return Selector(xpath=xpath)


def _as_selector(value: Selector | str | Mapping[str, Any] | None) -> Selector:
    """允许直接传字符串（视为精确 text）或 dict，降低 recipe 书写成本。"""
    if isinstance(value, Selector):
        return value
    if isinstance(value, str):
        return Selector(text=value)
    if isinstance(value, Mapping):
        return Selector(**value)
    return Selector()


# ---------------------------------------------------------------------------
# 结果结构与异常
# ---------------------------------------------------------------------------
@dataclass
class OpResult:
    """一次动作的结果。所有字段可被 JSON 序列化，便于直接落 exec_events 表。"""

    ok: bool
    action: str
    detail: dict[str, Any] = field(default_factory=dict)
    screenshot: str | None = None
    error: str | None = None
    ts: str = field(default_factory=lambda: _dt.datetime.now().isoformat(timespec="seconds"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "action": self.action,
            "detail": self.detail,
            "screenshot": self.screenshot,
            "error": self.error,
            "ts": self.ts,
        }


class UIAHaltError(RuntimeError):
    """失败即停信号：严格模式下任一动作失败抛出，上层转为执行器 halted 状态。

    携带触发的动作与原始 OpResult，便于钉钉告警带上下文与截图路径。
    """

    def __init__(self, result: OpResult):
        self.result = result
        super().__init__(f"UI 动作失败触发停机：{result.action} - {result.error}")


# ---------------------------------------------------------------------------
# 驱动器
# ---------------------------------------------------------------------------
class UIDriver:
    """uiautomator2 通用动作门面。

    参数
    ----
    device: 已连接的 u2 device（或兼容替身）。为 None 时首次动作不会自动连接——
            请用 :func:`connect` 或显式 ``bind()``；这样避免「偷偷连错设备」。
    shot_dir / screenshot_each_step: 每步截图留痕目录与开关。
    halt_on_failure: 失败即停；True 时失败抛 :class:`UIAHaltError`。
    step_hook: 每步回调 ``(OpResult) -> None``，用于钉钉/落库。
    default_timeout: wait/exists 的默认超时秒数。
    """

    def __init__(
        self,
        device: Any | None = None,
        *,
        shot_dir: str | Path | None = None,
        screenshot_each_step: bool = False,
        halt_on_failure: bool = False,
        step_hook: Callable[[OpResult], None] | None = None,
        default_timeout: float = 10.0,
    ):
        self._device = device
        self.shot_dir = Path(shot_dir) if shot_dir else None
        self.screenshot_each_step = screenshot_each_step
        self.halt_on_failure = halt_on_failure
        self.step_hook = step_hook
        self.default_timeout = default_timeout
        self._step_no = 0
        if self.shot_dir:
            self.shot_dir.mkdir(parents=True, exist_ok=True)

    # -- 设备绑定 ----------------------------------------------------------
    @property
    def device(self) -> Any:
        if self._device is None:
            raise RuntimeError("尚未绑定设备：请用 connect() 或 UIDriver(device=...) 注入。")
        return self._device

    def bind(self, device: Any) -> "UIDriver":
        """绑定/替换底层 u2 device（便于测试与换设备）。"""
        self._device = device
        return self

    # -- 内部：执行 + 留痕 + hook ------------------------------------------
    def _run(
        self,
        action: str,
        fn: Callable[[], Any],
        *,
        detail: Mapping[str, Any] | None = None,
        capture: bool | None = None,
    ) -> OpResult:
        """统一执行包装：异常 → OpResult；可选截图；回调 hook；失败即停。

        ``fn`` 的返回值并入 ``detail['value']``（若可判定为真值）。
        """
        info: dict[str, Any] = dict(detail or {})
        shot: str | None = None
        try:
            value = fn()
            if value is not None:
                info["value"] = value
            result = OpResult(ok=True, action=action, detail=info)
        except Exception as exc:  # noqa: BLE001 - 设备动作任何异常都要变成结构化失败
            result = OpResult(ok=False, action=action, detail=info,
                              error=f"{type(exc).__name__}: {exc}")

        # 截图留痕：显式 capture 优先；否则按全局开关（每步都截）
        want_shot = self.screenshot_each_step if capture is None else capture
        if want_shot:
            shot = self._take_screenshot(f"step{self._step_no:04d}_{action}")
            result.screenshot = shot

        self._step_no += 1
        if self.step_hook:
            try:
                self.step_hook(result)
            except Exception:  # hook 失败不能反过来打断动作链
                pass

        if not result.ok and self.halt_on_failure:
            raise UIAHaltError(result)
        return result

    def _resolve(self, selector: Selector):
        """把 Selector 变成 u2 的 UiObject；xpath 走 d.xpath 独立路径。"""
        if selector.xpath:
            return self.device.xpath(selector.xpath)
        return self.device(**selector.u2_kwargs())

    # -- 连接与设备信息 ----------------------------------------------------
    def device_info(self) -> OpResult:
        def _get():
            info = self.device.info
            return {
                "productName": info.get("productName"),
                "displayWidth": info.get("displayWidth"),
                "displayHeight": info.get("displayHeight"),
                "sdkInt": info.get("sdkInt"),
                "currentPackageName": info.get("currentPackageName"),
            }
        return self._run("device_info", _get)

    def current_app(self) -> OpResult:
        return self._run("current_app", lambda: self.device.app_current())

    def app_start(self, package: str) -> OpResult:
        return self._run("app_start", lambda: self.device.app_start(package),
                         detail={"package": package})

    def app_stop(self, package: str) -> OpResult:
        return self._run("app_stop", lambda: self.device.app_stop(package),
                         detail={"package": package})

    # -- 控件存在 / 等待 ---------------------------------------------------
    def exists(self, selector: Selector | str | Mapping[str, Any]) -> OpResult:
        sel = _as_selector(selector)
        return self._run("exists", lambda: bool(self._resolve(sel).exists()),
                         detail={"selector": sel.describe()})

    def wait(self, selector: Selector | str | Mapping[str, Any],
             timeout: float | None = None) -> OpResult:
        sel = _as_selector(selector)
        t = self.default_timeout if timeout is None else timeout
        return self._run("wait",
                         lambda: bool(self._resolve(sel).wait(timeout=t)),
                         detail={"selector": sel.describe(), "timeout": t})

    def wait_gone(self, selector: Selector | str | Mapping[str, Any],
                  timeout: float | None = None) -> OpResult:
        sel = _as_selector(selector)
        t = self.default_timeout if timeout is None else timeout
        return self._run("wait_gone",
                         lambda: bool(self._resolve(sel).wait_gone(timeout=t)),
                         detail={"selector": sel.describe(), "timeout": t})

    def get_text(self, selector: Selector | str | Mapping[str, Any]) -> OpResult:
        """回读控件文本——挂单后逐字段比对（设计 §5.2 ack 回读）用。"""
        sel = _as_selector(selector)
        return self._run("get_text", lambda: self._resolve(sel).get_text(),
                         detail={"selector": sel.describe(), "expect": sel.text})

    # -- 点击 / 长按 / 输入 ------------------------------------------------
    def tap(self, selector: Selector | str | Mapping[str, Any],
            timeout: float | None = None) -> OpResult:
        sel = _as_selector(selector)
        obj = self._resolve(sel)
        t = self.default_timeout if timeout is None else timeout

        def _do():
            if hasattr(obj, "click") and callable(obj.click):
                # u2 的 UiObject.click 支持 timeout；xpath 对象的签名不同
                try:
                    return obj.click(timeout=t)
                except TypeError:
                    return obj.click()
            return obj.click()

        return self._run("tap", _do, detail={"selector": sel.describe(), "timeout": t})

    def tap_xy(self, x: int, y: int) -> OpResult:
        """坐标点击——自绘/WebView 页无 accessibility 节点时的降级手段。"""
        return self._run("tap_xy", lambda: self.device.click(x, y),
                         detail={"x": x, "y": y})

    def long_tap(self, selector: Selector | str | Mapping[str, Any],
                 duration: float = 0.6) -> OpResult:
        sel = _as_selector(selector)
        obj = self._resolve(sel)
        return self._run("long_tap", lambda: obj.long_click(duration),
                         detail={"selector": sel.describe(), "duration": duration})

    def long_tap_xy(self, x: int, y: int, duration: float = 0.6) -> OpResult:
        return self._run("long_tap_xy", lambda: self.device.long_click(x, y, duration),
                         detail={"x": x, "y": y, "duration": duration})

    def input_text(self, selector: Selector | str | Mapping[str, Any], text: str,
                   clear: bool = True) -> OpResult:
        """输入文本：默认先清空。资金账户的价格/数量/代码框统一走这里。"""
        sel = _as_selector(selector)
        obj = self._resolve(sel)

        def _do():
            if clear:
                obj.clear_text()
            obj.set_text(text)
            return text

        return self._run("input_text", _do,
                         detail={"selector": sel.describe(), "text": text, "clear": clear})

    def clear_text(self, selector: Selector | str | Mapping[str, Any]) -> OpResult:
        sel = _as_selector(selector)
        return self._run("clear_text", lambda: self._resolve(sel).clear_text(),
                         detail={"selector": sel.describe()})

    # -- 手势 / 按键 ------------------------------------------------------
    def swipe(self, x1: int, y1: int, x2: int, y2: int,
              duration: float = 0.4) -> OpResult:
        return self._run("swipe", lambda: self.device.swipe(x1, y1, x2, y2, duration),
                         detail={"from": [x1, y1], "to": [x2, y2], "duration": duration})

    def press(self, key: str) -> OpResult:
        """系统按键：back / home / enter / power 等。"""
        return self._run("press", lambda: self.device.press(key), detail={"key": key})

    # -- 截图 / 控件树 ----------------------------------------------------
    def _take_screenshot(self, stem: str) -> str | None:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in stem)
        name = f"{_dt.datetime.now().strftime('%Y%m%d_%H%M%S')}_{safe}_{uuid.uuid4().hex[:6]}.png"
        target = (self.shot_dir or Path(".")) / name
        try:
            self.device.screenshot(str(target))
            return str(target)
        except Exception:  # 截图失败不应掩盖主动作结果
            return None

    def screenshot(self, save: bool = True, name: str = "screen") -> OpResult:
        """截图。save=True 落 shot_dir；save=False 只返回内存对象引用（不落盘）。"""
        if not save:
            return self._run("screenshot", lambda: self.device.screenshot(),
                             detail={"saved": False})
        shot = self._take_screenshot(name)
        if shot is None:
            return OpResult(ok=False, action="screenshot",
                            detail={"saved": True}, error="截图落盘失败")
        return OpResult(ok=True, action="screenshot",
                        detail={"saved": True, "path": shot}, screenshot=shot)

    def dump_hierarchy(self, save: bool = False, name: str = "hierarchy") -> OpResult:
        """抓控件树 XML。save=True 时另存到 shot_dir（同目录便于与截图配对）。"""
        def _do():
            xml = self.device.dump_hierarchy()
            if save:
                safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
                path = (self.shot_dir or Path(".")) / (
                    f"{_dt.datetime.now().strftime('%Y%m%d_%H%M%S')}_{safe}_{uuid.uuid4().hex[:6]}.xml")
                path.write_text(xml, encoding="utf-8")
                return {"xml": xml, "path": str(path)}
            return {"xml": xml}
        return self._run("dump_hierarchy", _do, detail={"saved": save})


# ---------------------------------------------------------------------------
# 连接工厂 / 自检
# ---------------------------------------------------------------------------
def connect(
    serial: str | None = None,
    addr: str | None = None,
    *,
    shot_dir: str | Path | None = None,
    screenshot_each_step: bool = False,
    halt_on_failure: bool = False,
    step_hook: Callable[[OpResult], None] | None = None,
    default_timeout: float = 10.0,
    wait_device: bool = False,
) -> UIDriver:
    """连接设备并返回 UIDriver。

    serial: adb 设备序列号（多设备时必填）；addr: WiFi 连接地址 ``ip:port``。
    两者都不传时由 u2 自动选择当前唯一设备。wait_device=True 时等待设备就绪。
    """
    u2 = _import_u2()
    if addr:
        raw = u2.connect(addr)
    elif serial:
        raw = u2.connect_usb(serial)
    else:
        raw = u2.connect()
    if wait_device and hasattr(raw, "wait_ready"):
        raw.wait_ready()
    return UIDriver(
        raw,
        shot_dir=shot_dir,
        screenshot_each_step=screenshot_each_step,
        halt_on_failure=halt_on_failure,
        step_hook=step_hook,
        default_timeout=default_timeout,
    )


def device_probe() -> dict[str, Any]:
    """连通性自检：列 adb 设备 + 前台包。失败返回结构化原因，不抛异常。

    对应 spike_uia_connect.py 的第一步，但作为可复用诊断函数。
    """
    import subprocess

    out: dict[str, Any] = {"adb": None, "u2": None, "devices": [], "errors": []}
    try:
        p = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True, timeout=10)
        out["adb"] = "ok" if p.returncode == 0 else f"exit {p.returncode}"
        rows = [ln.split() for ln in p.stdout.splitlines()[1:] if ln.strip()]
        out["devices"] = [
            {"serial": r[0], "state": r[1] if len(r) > 1 else "?"}
            for r in rows
        ]
        if any(r.get("state") == "unauthorized" for r in out["devices"]):
            out["errors"].append("平板有未授权弹窗：解锁平板点『一律允许』后重试。")
        if not any(r.get("state") == "device" for r in out["devices"]):
            out["errors"].append("无 device 状态设备：检查 USB 调试与数据线。")
    except (FileNotFoundError, subprocess.SubprocessError) as exc:
        out["adb"] = "unavailable"
        out["errors"].append(f"adb 不可用：{exc}")

    try:
        u2 = _import_u2()
        d = u2.connect()
        out["u2"] = {
            "ok": True,
            "productName": d.info.get("productName"),
            "sdkInt": d.info.get("sdkInt"),
            "foreground": d.app_current().get("package"),
        }
    except Exception as exc:  # noqa: BLE001 - 诊断函数吞异常并回报
        out["u2"] = {"ok": False}
        out["errors"].append(f"u2 连接失败：{exc}")
    return out
