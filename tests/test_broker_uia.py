"""broker 通用动作封装与控件树解析单测。

全程不依赖真机、不依赖 uiautomator2 包：用 FakeDevice 注入 UIDriver。
运行：pytest tests/test_broker_uia.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from stock_selector.broker.hierarchy import (  # noqa: E402
    find_nodes, find_one, is_webview_or_compose, parse_hierarchy, summarize,
)
from stock_selector.broker.uia_driver import (  # noqa: E402
    OpResult, Selector, UIAHaltError, UIDriver, by_rid, by_text,
)


# ---------------------------------------------------------------------------
# Fake device：只实现 UIDriver 用到的 u2 接口片段
# ---------------------------------------------------------------------------
class FakeUiObject:
    def __init__(self, device, **sel):
        self.device = device
        self.sel = sel
        self.calls: list[str] = []

    def exists(self):
        self.device.log.append(("exists", self.sel))
        if self.sel.get("text") == "BOOM":
            raise RuntimeError("exists boom")
        return self.sel.get("text") in self.device.existing

    def wait(self, timeout=None):
        self.device.log.append(("wait", self.sel, timeout))
        return self.exists()

    def wait_gone(self, timeout=None):
        return not self.exists()

    def get_text(self):
        self.device.log.append(("get_text", self.sel))
        return self.device.texts.get(self.sel.get("text"), "")

    def click(self, timeout=None):
        self.device.log.append(("click", self.sel, timeout))
        if self.sel.get("text") == "BOOM":
            raise RuntimeError("click boom")
        return True

    def long_click(self, duration=0.5):
        self.device.log.append(("long_click", self.sel, duration))
        return True

    def clear_text(self):
        self.device.log.append(("clear_text", self.sel))
        return True

    def set_text(self, text):
        self.device.log.append(("set_text", self.sel, text))
        self.device.texts[self.sel.get("text", "t")] = text
        return True


class FakeDevice:
    def __init__(self, *, existing=None, texts=None, fail_screenshot=False):
        self.log: list = []
        self.existing = set(existing or [])
        self.texts = dict(texts or {})
        self.fail_screenshot = fail_screenshot
        self.info = {"productName": "FakePad", "displayWidth": 1200,
                     "displayHeight": 1920, "sdkInt": 30,
                     "currentPackageName": "com.x.stock"}
        self._screenshot_targets: list[str] = []

    def __call__(self, **sel):
        return FakeUiObject(self, **sel)

    def app_current(self):
        self.log.append(("app_current",))
        return {"package": "com.x.stock", "activity": ".BuyActivity"}

    def app_start(self, pkg):
        self.log.append(("app_start", pkg))
        return True

    def app_stop(self, pkg):
        self.log.append(("app_stop", pkg))
        return True

    def click(self, x, y):
        self.log.append(("click_xy", x, y))
        return True

    def long_click(self, x, y, duration=0.6):
        self.log.append(("long_click_xy", x, y, duration))
        return True

    def swipe(self, x1, y1, x2, y2, duration=0.4):
        self.log.append(("swipe", x1, y1, x2, y2, duration))
        return True

    def press(self, key):
        self.log.append(("press", key))
        return True

    def screenshot(self, path=None):
        self.log.append(("screenshot", path))
        if self.fail_screenshot:
            raise RuntimeError("screenshot boom")
        if path is not None:
            self._screenshot_targets.append(path)
            Path(path).write_bytes(b"fake-png")
            return path
        return "<PIL-IMAGE>"

    def dump_hierarchy(self):
        self.log.append(("dump_hierarchy",))
        return (
            '<hierarchy><node text="买入" resource-id="com.x:id/buy" '
            'class="android.widget.Button" clickable="true" bounds="[0,100][200,160]"/>'
            '<node text="价格" resource-id="com.x:id/price" '
            'class="android.widget.EditText" clickable="true" bounds="[0,200][200,260]"/>'
            '<node text="" resource-id="" class="io.flutter.view.FlutterView" '
            'clickable="false" bounds="[0,0][1200,1920]"/>'
            '</hierarchy>'
        )


# ---------------------------------------------------------------------------
# uia_driver 测试
# ---------------------------------------------------------------------------
def test_device_info_and_current_app():
    d = UIDriver(FakeDevice())
    info = d.device_info()
    assert info.ok and info.detail["value"]["displayWidth"] == 1200
    cur = d.current_app()
    assert cur.ok and cur.detail["value"]["package"] == "com.x.stock"


def test_selector_kwargs():
    sel = Selector(text="买入", resourceId="com.x:id/buy", instance=0)
    kw = sel.u2_kwargs()
    assert kw == {"text": "买入", "resourceId": "com.x:id/buy", "instance": 0}
    assert "text='买入'" in sel.describe()
    assert by_text("x").text == "x"
    assert by_rid("r").resourceId == "r"


def test_tap_and_tap_xy():
    dev = FakeDevice()
    d = UIDriver(dev)
    assert d.tap(by_text("买入")).ok
    assert d.tap_xy(720, 1280).ok
    assert ("click", {"text": "买入"}, 10.0) in dev.log
    assert ("click_xy", 720, 1280) in dev.log


def test_input_text_clears_then_sets():
    dev = FakeDevice()
    d = UIDriver(dev)
    r = d.input_text(by_rid("com.x:id/price"), "10.50")
    assert r.ok
    acts = [a for a in dev.log if a[0] in ("clear_text", "set_text")]
    assert acts[0][0] == "clear_text" and acts[1][0] == "set_text"
    assert acts[1][2] == "10.50"


def test_wait_and_exists():
    dev = FakeDevice(existing={"买入"})
    d = UIDriver(dev, default_timeout=3)
    assert d.exists(by_text("买入")).detail["value"] is True
    assert d.wait(by_text("买入")).detail["value"] is True
    assert d.wait(by_text("不存在")).detail["value"] is False


def test_get_text_reads_back():
    dev = FakeDevice(texts={"价格": "10.50"})
    d = UIDriver(dev)
    assert d.get_text(by_text("价格")).detail["value"] == "10.50"


def test_failure_returns_opresult_not_raise():
    dev = FakeDevice()
    d = UIDriver(dev)  # 默认非严格
    r = d.tap(by_text("BOOM"))
    assert not r.ok and "click boom" in r.error


def test_halt_on_failure_raises():
    dev = FakeDevice()
    d = UIDriver(dev, halt_on_failure=True)
    with pytest.raises(UIAHaltError) as ei:
        d.tap(by_text("BOOM"))
    assert ei.value.result.action == "tap"


def test_step_hook_called_each_step():
    seen: list[str] = []
    d = UIDriver(FakeDevice(), step_hook=lambda r: seen.append(r.action))
    d.tap(by_text("买入"))
    d.press("back")
    assert seen == ["tap", "press"]


def test_screenshot_each_step_and_explicit(monkeypatch, tmp_path):
    dev = FakeDevice()
    d = UIDriver(dev, shot_dir=tmp_path, screenshot_each_step=True)
    r = d.tap(by_text("买入"))
    assert r.ok and r.screenshot and Path(r.screenshot).exists()

    dev2 = FakeDevice(fail_screenshot=True)
    d2 = UIDriver(dev2)
    assert d2.screenshot(save=True).ok is False


def test_dump_hierarchy_saves_xml(tmp_path):
    dev = FakeDevice()
    d = UIDriver(dev, shot_dir=tmp_path)
    r = d.dump_hierarchy(save=True)
    assert r.ok and "买入" in r.detail["value"]["xml"]
    xml_path = Path(r.detail["value"]["path"])
    assert xml_path.exists() and xml_path.read_text(encoding="utf-8").startswith("<hierarchy")


def test_opresult_serializable():
    r = OpResult(ok=True, action="tap", detail={"x": 1})
    data = r.to_dict()
    assert data["ok"] is True and data["action"] == "tap" and data["ts"]


def test_device_not_bound_raises():
    d = UIDriver()
    with pytest.raises(RuntimeError, match="尚未绑定"):
        d.tap(by_text("x"))


# ---------------------------------------------------------------------------
# hierarchy 测试
# ---------------------------------------------------------------------------
XML = (
    '<hierarchy><node text="证券" resource-id="com.x:id/sec" class="android.widget.TextView" '
    'clickable="false" bounds="[10,20][110,60]"/>'
    '<node text="买入" resource-id="com.x:id/buy" class="android.widget.Button" '
    'clickable="true" bounds="[0,100][200,160]"/>'
    '<node text="" resource-id="" class="io.flutter.view.FlutterView" '
    'clickable="false" bounds="[0,0][1200,1920]"/>'
    '</hierarchy>'
)


def test_parse_and_iter():
    root = parse_hierarchy(XML)
    nodes = list(__import__("stock_selector.broker.hierarchy", fromlist=["iter_nodes"])
                 .iter_nodes(root))
    assert len(nodes) == 3
    buy = [n for n in nodes if n.text == "买入"][0]
    assert buy.simple_class == "Button" and buy.clickable is True
    assert buy.bounds_box() == (0, 100, 200, 160)
    assert buy.center() == (100, 130)


def test_find_nodes_filters():
    assert len(find_nodes(XML, keywords=["买入", "证券"])) == 2
    assert len(find_nodes(XML, text="买入", clickable=True)) == 1
    assert find_one(XML, resource_id="com.x:id/buy").text == "买入"
    assert find_one(XML, text="不存在") is None
    assert len(find_nodes(XML, keywords=["买入"], exclude_webview=True)) == 1


def test_webview_detection():
    root = parse_hierarchy(XML)
    nodes = list(__import__("stock_selector.broker.hierarchy", fromlist=["iter_nodes"])
                 .iter_nodes(root))
    assert sum(1 for n in nodes if is_webview_or_compose(n)) == 1


def test_summarize():
    s = summarize(XML, keywords=["买入", "证券"])
    assert s["total"] == 3 and s["clickable"] == 1
    assert s["keyword_hits"] == 2 and s["webview_or_compose"] == 1
    assert s["hit_sample"][0]["text"] in ("证券", "买入")


def test_bad_xml():
    with pytest.raises(ValueError):
        parse_hierarchy("")
    with pytest.raises(ValueError):
        parse_hierarchy("<not-closed>")
