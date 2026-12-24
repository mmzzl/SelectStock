#!/usr/bin/env python3
"""P0 spike 第一步：验证 adb 设备接入 + uiautomator2 连通。

跑法：python3 scripts/spike_uia_connect.py
期望：打印设备序列号、u2 版本、分辨率与前台的包名。失败会给出可执行的第一排查项。
"""
import subprocess
import sys


def main() -> int:
    out = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True).stdout
    print(out.rstrip())
    rows = [l for l in out.splitlines()[1:] if l.strip()]
    ready = [l for l in rows if l.split()[-1] == "device"]
    unauthorized = [l for l in rows if "unauthorized" in l]
    if unauthorized:
        print("✗ 平板上有未授权的指纹弹窗——解锁平板点『一律允许』后重跑。")
        return 1
    if not ready:
        print("✗ 没有处于 device 状态的设备。排查项：USB 调试是否开启 / 这条 USB 线是否支持数据传输。")
        return 1

    try:
        import uiautomator2 as u2
    except ImportError:
        print("✗ pip install uiautomator2 之后再跑（服务器侧，平板侧还要装 agent：python3 -m uiautomator2 init）。")
        return 1

    d = u2.connect()
    info = d.info
    print("u2 连通 ✓")
    print("  productName:", info.get("productName"))
    print("  分辨率    :", info.get("displayWidth"), "x", info.get("displayHeight"))
    print("  安卓 SDK  :", info.get("sdkInt"))
    cur = d.app_current()
    print("  前台应用  :", cur.get("package"), "/", cur.get("activity"))
    print("\n下一步：先在平板上打开券商 App 停在买入页，再跑 scripts/spike_uia_dump.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
