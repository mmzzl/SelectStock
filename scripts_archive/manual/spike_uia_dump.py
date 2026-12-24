#!/usr/bin/env python3
"""P0 spike 第二步：在券商 App 的买入页上抓控件树 + 截图，判「四要素」能不能定位。

跑法：平板停在券商 App 买入页 → python3 scripts/spike_uia_dump.py
产物：data/exec/spike/ 下 hierarchy.xml、screen.png，终端打印候选控件与自绘嫌疑判定。
本脚本是 spike 件：临时、可弃、不进正式链路。
"""
import datetime
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

KEYS = ("证券", "买入", "卖出", "委托", "价格", "数量", "下单", "撤单")
OUT = Path("data/exec/spike")


def nodes_of_interest(root: ET.Element):
    for node in root.iter("node"):
        text = node.get("text", "")
        rid = node.get("resource-id", "")
        cls = node.get("class", "")
        clickable = node.get("clickable") == "true"
        interesting = clickable or text or ("eta" in cls and (text or rid))
        if not interesting:
            continue
        hit = any(k in (text + rid) for k in KEYS)
        yield hit, text, rid, cls, clickable, node.get("bounds", "")


def main() -> int:
    try:
        import uiautomator2 as u2
    except ImportError:
        print("✗ pip install uiautomator2")
        return 1

    d = u2.connect()
    cur = d.app_current()
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%H%M%S")
    xml = d.dump_hierarchy()
    xml_path = OUT / f"hierarchy_{stamp}.xml"
    xml_path.write_text(xml)
    shot = OUT / f"screen_{stamp}.png"
    d.screenshot(str(shot))

    root = ET.fromstring(xml)
    rows = list(nodes_of_interest(root))
    hits = [r for r in rows if r[0]]
    web = [n for n in root.iter("node") if n.get("class", "").startswith(("android.webkit.WebView", "io.flutter"))]

    print(f"前台: {cur.get('package')}/{cur.get('activity')}")
    print(f"控件树: {xml_path}  截图: {shot}")
    print(f"\n== 关键词命中控件（四要素应在这里面）==")
    for hit, text, rid, cls, click, bounds in hits[:40]:
        print(f"  text={text!r:20} id={rid or '—':52} cls={cls.split('.')[-1]:14} click={click} bounds={bounds}")
    if not hits:
        print("  （零命中——把 xml/截图发回去看）")
    print(f"\n== 自绘/WebView 嫌疑节点: {len(web)} 个 ==")
    if web:
        print("  ⚠ 页面含 WebView/Flutter 层，uiautomator 只可能抓到壳内 accessibility 节点，判据以命中列表为准")
    verdict = (
        "spike 侧初判：命中 ≥4 类（代码框/价格框/数量框/下单按钮）→ 通过；"
        "零命中或只有壳 → 把截图和 xml 带回给工程师人工看。"
    )
    print(f"\n{verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
