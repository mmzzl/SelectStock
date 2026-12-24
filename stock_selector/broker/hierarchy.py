#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""控件树（dump_hierarchy XML）解析纯函数。

与 uia_driver 的分工：driver 负责「操作设备」，本模块负责「读懂控件树」——
纯 Python、零设备依赖、可直接单测。供 spike 判「四要素」能否定位、recipe 写控件
匹配规则、以及回读字段比对使用。

uiautomator2 的 hierarchy XML 形如：
    <hierarchy ...><node text="买入" resource-id="com.x:id/buy"
        class="android.widget.Button" clickable="true" bounds="[0,100][200,160]">...
    </node></hierarchy>
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Iterable, Iterator

__all__ = [
    "UiNode",
    "parse_hierarchy",
    "iter_nodes",
    "is_webview_or_compose",
    "find_nodes",
    "find_one",
    "summarize",
]


@dataclass
class UiNode:
    """一个控件节点的扁平视图。"""

    text: str
    resource_id: str
    cls: str
    clickable: bool
    enabled: bool
    bounds: str
    element: ET.Element | None = None

    @property
    def simple_class(self) -> str:
        return self.cls.split(".")[-1] if self.cls else ""

    def bounds_box(self) -> tuple[int, int, int, int] | None:
        """把 ``[l,t][r,b]`` 解析为 (left, top, right, bottom)；失败返回 None。"""
        nums = re.findall(r"-?\d+", self.bounds or "")
        if len(nums) != 4:
            return None
        return tuple(int(n) for n in nums)  # type: ignore[return-value]

    def center(self) -> tuple[int, int] | None:
        box = self.bounds_box()
        if not box:
            return None
        l, t, r, b = box
        return (l + r) // 2, (t + b) // 2


def _node_from_element(el: ET.Element) -> UiNode:
    return UiNode(
        text=el.get("text", "") or "",
        resource_id=el.get("resource-id", "") or "",
        cls=el.get("class", "") or "",
        clickable=el.get("clickable") == "true",
        enabled=el.get("enabled") != "false",
        bounds=el.get("bounds", "") or "",
        element=el,
    )


def parse_hierarchy(xml: str) -> ET.Element:
    """把 XML 字符串解析为 ElementTree 根；空/坏 XML 抛 ValueError。"""
    if not xml or not xml.strip():
        raise ValueError("hierarchy XML 为空")
    try:
        return ET.fromstring(xml)
    except ET.ParseError as exc:
        raise ValueError(f"hierarchy XML 解析失败：{exc}") from exc


def iter_nodes(xml_or_root: str | ET.Element) -> Iterator[UiNode]:
    root = parse_hierarchy(xml_or_root) if isinstance(xml_or_root, str) else xml_or_root
    for el in root.iter("node"):
        yield _node_from_element(el)


def is_webview_or_compose(node: UiNode) -> bool:
    """节点是否属于 WebView / Flutter / Compose 自绘层。

    这类页面 uiautomator 通常只抓到壳，控件判据需谨慎（见 spike dump 注释）。
    """
    c = node.cls
    return c.startswith((
        "android.webkit.WebView",
        "io.flutter",
        "androidx.compose",
    )) or "WebView" in c


def find_nodes(
    xml_or_root: str | ET.Element,
    *,
    keywords: Iterable[str] = (),
    text: str | None = None,
    resource_id: str | None = None,
    cls: str | None = None,
    clickable: bool | None = None,
    exclude_webview: bool = False,
) -> list[UiNode]:
    """多条件筛选控件（条件之间 AND；keywords 之间 OR）。

    keywords / text / resource_id 都是子串匹配，忽略大小写。
    """
    kws = [k.lower() for k in keywords if k]
    text_l = text.lower() if text else None
    rid_l = resource_id.lower() if resource_id else None
    cls_l = cls.lower() if cls else None

    out: list[UiNode] = []
    for node in iter_nodes(xml_or_root):
        if exclude_webview and is_webview_or_compose(node):
            continue
        hay = (node.text + " " + node.resource_id).lower()
        if kws and not any(k in hay for k in kws):
            continue
        if text_l is not None and text_l not in node.text.lower():
            continue
        if rid_l is not None and rid_l not in node.resource_id.lower():
            continue
        if cls_l is not None and cls_l not in node.cls.lower():
            continue
        if clickable is not None and node.clickable != clickable:
            continue
        out.append(node)
    return out


def find_one(xml_or_root: str | ET.Element, **kw) -> UiNode | None:
    """返回首个匹配控件；无匹配返回 None。"""
    nodes = find_nodes(xml_or_root, **kw)
    return nodes[0] if nodes else None


def summarize(xml_or_root: str | ET.Element, keywords: Iterable[str] = ()) -> dict:
    """给 spike / 告警用的控件树概览：总数、可点击数、关键词命中、自绘层节点数。"""
    nodes = list(iter_nodes(xml_or_root))
    hits = find_nodes(xml_or_root, keywords=keywords) if list(keywords) else []
    web = [n for n in nodes if is_webview_or_compose(n)]
    return {
        "total": len(nodes),
        "clickable": sum(1 for n in nodes if n.clickable),
        "with_text": sum(1 for n in nodes if n.text),
        "keyword_hits": len(hits),
        "webview_or_compose": len(web),
        "hit_sample": [
            {"text": n.text, "resource_id": n.resource_id,
             "class": n.simple_class, "bounds": n.bounds}
            for n in hits[:20]
        ],
    }
