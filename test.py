import asyncio
import json
import os
import argparse
from datetime import datetime
from urllib.parse import urlparse

# 导入你现有的 BrowserManager
from browser_manager import BrowserManager


async def get_raw_dom_tree(page):
    """
    通过 JS 注入获取页面 body 的原始层级结构 JSON
    """
    return await page.evaluate("""() => {
        function serializeNode(node) {
            if (node.nodeType !== 1) return null; // 仅处理元素节点

            const obj = {
                tag: node.tagName.toLowerCase(),
                ref: node.getAttribute('data-geonav-ref') || undefined, // 尝试匹配你的 ref
                attributes: {},
                children: []
            };

            // 捕获关键属性
            const importantAttrs = ['id', 'class', 'role', 'type', 'name', 'href', 'aria-label'];
            for (let attr of importantAttrs) {
                if (node.hasAttribute(attr)) {
                    obj.attributes[attr] = node.getAttribute(attr);
                }
            }

            // 递归子节点
            for (let child of node.children) {
                const childObj = serializeNode(child);
                if (childObj) obj.children.push(childObj);
            }
            return obj;
        }
        return serializeNode(document.body);
    }""")


async def main():
    parser = argparse.ArgumentParser(description="空间感知 DOM 提取独立测试脚本")
    parser.add_argument("--outdir", default="./dom_results", help="结果保存目录 (默认: ./dom_results)")
    parser.add_argument("--proxy", default=None, help="代理地址 (例如: http://127.0.0.1:7897)")
    args = parser.parse_args()

    outdir = args.outdir
    proxy = args.proxy

    print("=" * 60)
    print("🌍 GeoNavigator DOM 提取对比工具 (JSON 版)")
    print("=" * 60)

    # 1. 控制台交互式获取网址
    while True:
        url = input("\n👉 请输入要解析的网址 (直接按回车或输入 'q' 退出): ").strip()
        if not url or url.lower() == 'q': return
        if not url.startswith("http"): url = "https://" + url
        break

    os.makedirs(outdir, exist_ok=True)
    domain = urlparse(url).netloc.replace(":", "_")
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    prefix = f"{domain}_{timestamp}"

    print(f"🚀 初始化浏览器...")
    bm = BrowserManager(proxy_url=proxy)
    await bm.ensure_browser()

    print(f"🌐 正在导航并等待加载...")
    nav_res = await bm.navigate(url, wait_until="networkidle", timeout=60000)
    if not nav_res.get("success"):
        print(f"❌ 导航失败: {nav_res.get('error')}")
        await bm.close()
        return

    await asyncio.sleep(2)  # 等待渲染稳定

    # ---------------------------------------------------------
    # 2. 保存处理前结果 (原始结构化 DOM 树)
    # ---------------------------------------------------------
    print("📥 正在提取【原始层级 DOM 树】JSON...")
    raw_tree = await get_raw_dom_tree(bm.page)

    raw_dom_path = os.path.join(outdir, f"{prefix}_raw_tree.json")
    with open(raw_dom_path, "w", encoding="utf-8") as f:
        json.dump(raw_tree, f, ensure_ascii=False, indent=2)
    print(f"✅ 原始 DOM 树已保存至: {raw_dom_path}")

    # ---------------------------------------------------------
    # 3. 保存提取后结果 (空间感知平铺 DOM)
    # ---------------------------------------------------------
    print("🧠 正在执行【空间感知 DOM】扫描提取...")
    # 调用你代码中的 snapshot
    snapshot_res = await bm.snapshot(compact=True)

    spatial_dom_path = os.path.join(outdir, f"{prefix}_spatial_dom.json")
    with open(spatial_dom_path, "w", encoding="utf-8") as f:
        json.dump(snapshot_res, f, ensure_ascii=False, indent=2)
    print(f"✅ 空间感知 DOM 已保存至: {spatial_dom_path}")

    # ---------------------------------------------------------
    # 4. 打印对比摘要
    # ---------------------------------------------------------
    if snapshot_res.get("success"):
        print("\n" + "-" * 30)
        print(f"📊 提取成功！")
        print(f"  • 原始树结构已保存为 JSON 对象 (包含 Tag/ID/Class 层级)")
        print(f"  • 空间增强结果包含 {snapshot_res.get('total_count')} 个扁平化交互元素")
        print(f"  • 布局概览: {snapshot_res.get('layout_summary', '无')[:100]}...")
        print("-" * 30)

    await bm.close()


if __name__ == "__main__":
    asyncio.run(main())