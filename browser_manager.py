import json
import re
import os
import asyncio
import hashlib
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple
from urllib.parse import urlparse


class BrowserManager:
    """Playwright 浏览器管理器 — Unified 空间感知DOM 架构"""

    def __init__(self, download_dir: str = "./downloads", proxy_url: Optional[str] = None):
        self.playwright = None
        self.browser = None
        self.context = None
        self._pages: Dict[str, Any] = {}
        self._active_tab_id: Optional[str] = None
        self.download_dir = Path(download_dir)
        self._launched = False
        self._proxy_url: Optional[str] = proxy_url
        self._need_restart = False

        self._ref_map: Dict[str, Any] = {}
        self._ref_snapshot_id: int = 0
        self._pending_downloads: Dict[str, Dict] = {}
        self._download_dir_override: Optional[str] = None

        self.dialog_history: list = []
        self.last_dialog: dict = None
        self._dialog_auto_dismiss = True
        self._armed_dialog: Optional[Dict] = None

        self._new_pages_since_last_action: List[Any] = []
        self._on_download_complete_callback = None

        # Only compact fingerprints are retained. Historical DOM payloads are
        # never stored here.
        self._page_state_signatures: Dict[str, str] = {}

        # ★ 消融实验: 空间感知DOM 开关
        self.som_enabled: bool = True



    @property
    def page(self):
        if self._active_tab_id and self._active_tab_id in self._pages:
            p = self._pages[self._active_tab_id]
            if not p.is_closed():
                return p
        for tid, p in list(self._pages.items()):
            if not p.is_closed():
                self._active_tab_id = tid
                return p
        return None

    def _page_state_key(self, page) -> str:
        for tab_id, candidate in self._pages.items():
            if candidate is page:
                return tab_id
        return str(id(page))

    @staticmethod
    def _build_state_signature(url: str, title: str,
                               elements: Any) -> str:
        """Build a stable digest without retaining the page DOM."""
        stable_elements = []
        values = elements.values() if isinstance(elements, dict) else elements or []
        for info in values:
            if not isinstance(info, dict):
                continue
            stable_elements.append({
                "role": info.get("role", ""),
                "name": str(info.get("name", ""))[:160],
                "href": str(info.get("href", ""))[:240],
                "value": str(info.get("value", ""))[:160],
                "checked": info.get("checked"),
                "selected": info.get("selected"),
                "disabled": bool(info.get("disabled", False)),
            })
        stable_elements.sort(
            key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False)
        )
        payload = {
            "url": url or "",
            "title": title or "",
            "elements": stable_elements,
        }
        encoded = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:20]

    async def _capture_page_state(self, page) -> Dict[str, Any]:
        """Capture a small semantic page summary and immediately hash it."""
        try:
            summary = await page.evaluate(r"""() => {
                const selectors = [
                    'a[href]', 'button', 'input', 'select', 'textarea',
                    '[role="button"]', '[role="link"]', '[role="dialog"]',
                    '[role="status"]', '[role="alert"]', 'h1', 'h2', 'h3',
                    '[contenteditable="true"]'
                ];
                const visible = (el) => {
                    const s = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return s.display !== 'none' && s.visibility !== 'hidden'
                        && r.width > 0 && r.height > 0;
                };
                const nodes = Array.from(document.querySelectorAll(selectors.join(',')))
                    .filter(visible).slice(0, 180).map((el) => ({
                        role: el.getAttribute('role') || el.tagName.toLowerCase(),
                        name: (el.getAttribute('aria-label') || el.innerText
                            || el.getAttribute('placeholder') || '').trim().slice(0, 160),
                        href: (el.href || '').slice(0, 240),
                        value: ('value' in el ? String(el.value) : '').slice(0, 160),
                        checked: ('checked' in el ? Boolean(el.checked) : null),
                        selected: ('selected' in el ? Boolean(el.selected) : null),
                        disabled: Boolean(el.disabled),
                    }));
                return {url: location.href, title: document.title, elements: nodes};
            }""")
            signature = self._build_state_signature(
                summary.get("url", page.url), summary.get("title", ""),
                summary.get("elements", []),
            )
            return {
                "url": summary.get("url", page.url),
                "title": summary.get("title", ""),
                "signature": signature,
            }
        except Exception:
            title = ""
            try:
                title = await page.title()
            except Exception:
                pass
            return {
                "url": page.url,
                "title": title,
                "signature": self._build_state_signature(page.url, title, []),
            }

    def set_proxy(self, proxy_url: Optional[str]):
        old = self._proxy_url
        self._proxy_url = proxy_url
        if old != proxy_url and self._launched:
            self._need_restart = True

    async def ensure_browser(self):
        if self._need_restart and self._launched:
            await self.close()
            self._need_restart = False
        if self._launched and self.page and not self.page.is_closed():
            return

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            raise RuntimeError("需要安装 playwright: pip install playwright && playwright install chromium")

        self.playwright = await async_playwright().start()

        args = [
            '--disable-dev-shm-usage',
            '--disable-blink-features=AutomationControlled',
        ]

        # ★ 修复: 使用 Playwright 原生 proxy 参数，而非 --proxy-server chromium arg
        # --proxy-server 不会被 BrowserContext 继承，且 DNS 仍走本地（会被污染）
        # Playwright 原生 proxy 会正确代理所有请求（包括 DNS 远程解析）
        launch_kwargs = {"headless": True, "args": args}
        if self._proxy_url:
            launch_kwargs["proxy"] = {"server": self._proxy_url}
            print(f"🌐 [浏览器] 使用 Playwright 原生代理: {self._proxy_url}")

        self.browser = await self.playwright.chromium.launch(**launch_kwargs)
        self.context = await self.browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
            ),
            accept_downloads=True,
            ignore_https_errors=True,
        )
        self.context.on("page", self._on_new_page)
        page = await self.context.new_page()
        self._active_tab_id = self._register_page(page)
        self._launched = True

    def _register_page(self, page) -> str:
        tab_id = f"tab_{len(self._pages)}_{id(page) % 10000}"
        self._pages[tab_id] = page

        async def on_dialog(dialog):
            info = {
                "type": dialog.type,
                "message": dialog.message,
                "default_value": dialog.default_value,
                "timestamp": datetime.now().isoformat(),
            }
            if self._armed_dialog:
                action = self._armed_dialog.get("action", "accept")
                text = self._armed_dialog.get("text", "")
                if action == "dismiss":
                    await dialog.dismiss()
                else:
                    await dialog.accept(text)
                info["action_taken"] = action
                self._armed_dialog = None
            elif self._dialog_auto_dismiss:
                await dialog.accept()
                info["action_taken"] = "auto_accepted"
            self.last_dialog = info
            self.dialog_history.append(info)

        page.on("dialog", on_dialog)
        page.on("download", lambda dl: self._on_download_sync(dl))

        return tab_id

    def _on_new_page(self, page):
        self._register_page(page)
        self._new_pages_since_last_action.append(page)

    @staticmethod
    def _safe_filename(filename: str, fallback: str = "download") -> str:
        name = Path(str(filename or fallback).replace("\\", "/")).name
        name = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", name).strip(" .")
        return name or fallback

    def _on_download_sync(self, download):
        suggested = self._safe_filename(download.suggested_filename, f"dl_{datetime.now().strftime('%H%M%S')}")
        save_dir = Path(self._download_dir_override or self.download_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        save_path = save_dir / suggested

        for existing in self._pending_downloads.values():
            if (existing.get("filename") == suggested
                    and existing.get("status") == "downloading"
                    and existing.get("_download_obj") is not None):
                print(f"⚠️ [浏览器下载] 跳过重复: {suggested} (已有一个在队列中)")
                return

        dl_id = f"dl_{id(download)}"
        self._pending_downloads[dl_id] = {
            "filename": suggested,
            "url": download.url,
            "status": "downloading",
            "path": str(save_path),
            "_download_obj": download,
        }
        print(f"📥 [浏览器下载] 检测到: {suggested} → {save_path}")
        print(f"   URL: {download.url[:100]}")

    def set_download_dir(self, path: str):
        self._download_dir_override = path

    def consume_downloads(self) -> List[Dict]:
        completed = []
        for d in self._pending_downloads.values():
            if d["status"] in ("completed", "failed"):
                clean = {k: v for k, v in d.items() if k != "_download_obj"}
                completed.append(clean)
        for dl_id in [
            k for k, v in self._pending_downloads.items()
            if v["status"] in ("completed", "failed")
        ]:
            del self._pending_downloads[dl_id]
        return completed

    def _has_pending_native_downloads(self) -> bool:
        return any(
            d.get("_download_obj") is not None and d.get("status") == "downloading"
            for d in self._pending_downloads.values()
        )

    async def _collect_any_downloads(self, timeout_seconds: float = 30) -> List[Dict]:
        completed = self.consume_downloads()
        if completed:
            return completed
        if self._has_pending_native_downloads():
            return await self._do_save_pending_downloads()
        return []

    @staticmethod
    def _looks_like_download_url(url: str) -> bool:
        lower = (url or "").lower().split("?", 1)[0]
        return any(kw in lower for kw in [
            "/download", "/downfile", "/getfile", "download=", "action=download",
            "attachment", ".tar.gz", ".zip", ".tif", ".tiff", ".hdf", ".h5",
            ".hdf5", ".nc", ".grib", ".gpkg", ".geojson", ".json", ".kmz",
            ".kml", ".shp", ".7z", ".rar", ".gz",
        ])

    # ==================== 多 Tab 与 导航 ====================

    async def list_tabs(self) -> Dict[str, Any]:
        await self.ensure_browser()
        tabs = []
        for tid, p in list(self._pages.items()):
            if p.is_closed():
                continue
            tabs.append({
                "tab_id": tid, "url": p.url,
                "title": await p.title(),
                "active": tid == self._active_tab_id,
            })
        return {"success": True, "tabs": tabs, "count": len(tabs)}

    async def focus_tab(self, tab_id: str) -> Dict[str, Any]:
        if tab_id not in self._pages or self._pages[tab_id].is_closed():
            return {"success": False, "error": f"Tab 不存在: {tab_id}"}
        self._active_tab_id = tab_id
        page = self._pages[tab_id]
        await page.bring_to_front()
        self._invalidate_refs()
        return {"success": True, "tab_id": tab_id, "url": page.url, "title": await page.title()}

    async def close_tab(self, tab_id: Optional[str] = None) -> Dict[str, Any]:
        if tab_id and tab_id in self._pages:
            p = self._pages[tab_id]
            if not p.is_closed():
                await p.close()
            del self._pages[tab_id]
            if self._active_tab_id == tab_id:
                self._active_tab_id = None
                for tid, pp in self._pages.items():
                    if not pp.is_closed():
                        self._active_tab_id = tid
                        break
            return {"success": True, "closed": tab_id}
        elif tab_id is None:
            for tid, p in list(self._pages.items()):
                if not p.is_closed():
                    await p.close()
            self._pages.clear()
            self._active_tab_id = None
            return {"success": True, "closed": "all"}
        return {"success": False, "error": f"Tab 不存在: {tab_id}"}

    async def navigate(self, url: str, wait_until: str = "domcontentloaded",
                       timeout: int = 60000, new_tab: bool = False) -> Dict[str, Any]:
        await self.ensure_browser()
        self._invalidate_refs()
        if new_tab:
            page = await self.context.new_page()
            self._active_tab_id = self._register_page(page)
        else:
            page = self.page
            if not page:
                page = await self.context.new_page()
                self._active_tab_id = self._register_page(page)

        try:
            resp = await page.goto(url, wait_until=wait_until, timeout=timeout)
            await self._wait_for_redirect_settle(page)
            result = {
                "success": True, "url": page.url,
                "title": await page.title(),
                "status": resp.status if resp else 0,
                "tab_id": self._active_tab_id,
            }
            popup_info = await self._auto_dismiss_dom_popups(page)
            if popup_info:
                result["popup_dismissed"] = popup_info
            self._attach_dialog(result)
            return result
        except Exception as e:
            err = str(e)
            if "Timeout" in err:
                try:
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=5000)
                    except Exception:
                        pass
                    current_url = page.url or ""
                    if current_url and current_url != "about:blank":
                        result = {
                            "success": True,
                            "url": current_url,
                            "title": await page.title(),
                            "status": 0,
                            "tab_id": self._active_tab_id,
                            "_navigation_timeout_soft": True,
                            "message": (
                                "Navigation timed out waiting for full page load, "
                                "but the document is usable. Continue with snapshot."
                            ),
                        }
                        self._attach_dialog(result)
                        return result
                except Exception:
                    pass
            transient_errors = (
                "ERR_CONNECTION_CLOSED",
                "ERR_CONNECTION_RESET",
                "ERR_NETWORK_CHANGED",
                "ERR_TIMED_OUT",
                "ERR_TUNNEL_CONNECTION_FAILED",
            )
            if any(marker in err for marker in transient_errors):
                last_error = err
                for attempt in range(2):
                    await asyncio.sleep(1.0 + attempt)
                    try:
                        if self._proxy_url and attempt == 0:
                            await self.close()
                            await self.ensure_browser()
                            page = self.page
                        elif page.is_closed():
                            page = await self.context.new_page()
                            self._active_tab_id = self._register_page(page)
                        resp = await page.goto(
                            url, wait_until="domcontentloaded",
                            timeout=min(timeout, 30000),
                        )
                        await self._wait_for_redirect_settle(page)
                        result = {
                            "success": True, "url": page.url,
                            "title": await page.title(),
                            "status": resp.status if resp else 0,
                            "tab_id": self._active_tab_id,
                            "_network_retry": attempt + 1,
                        }
                        self._attach_dialog(result)
                        return result
                    except Exception as retry_error:
                        last_error = str(retry_error)
                return {"success": False, "error": f"??????: {last_error}"}

            if self._proxy_url and ("ERR_CONNECTION" in err or "ERR_TUNNEL" in err):
                try:
                    await self.close()
                    await self.ensure_browser()
                    page = self.page
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                    return {
                        "success": True, "url": page.url,
                        "title": await page.title(),
                        "status": resp.status if resp else 0,
                        "_proxy_retry": True,
                    }
                except Exception as e2:
                    return {"success": False, "error": f"??????: {str(e2)}"}
            return {"success": False, "error": f"????: {err}"}

    async def go_back(self) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        self._invalidate_refs()
        await page.go_back()
        return {"success": True, "url": page.url, "title": await page.title()}

    async def go_forward(self) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        self._invalidate_refs()
        await page.go_forward()
        return {"success": True, "url": page.url, "title": await page.title()}

    async def reload(self) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        self._invalidate_refs()
        await page.reload()
        return {"success": True, "url": page.url, "title": await page.title()}

    # ==================================================================
    # ★★★ 空间DOM★★★
    # ==================================================================

    async def snapshot(self, compact: bool = True,
                       selector: Optional[str] = None,
                       focus_selector: Optional[str] = None) -> Dict[str, Any]:
        """
        获取页面快照。
        Args:
            compact: 是否压缩输出
            selector: 旧参数，保留兼容
            focus_selector: ★ v7.1 新增 — 聚焦扫描。
                传入 CSS 选择器 (如 '[role="dialog"]', '.popup-panel', '#download-panel')，
                DOM 扫描将 **仅限于该容器内部的元素**，大幅减少噪音，
                确保弹窗/面板内的文件链接不会被页面主体元素挤掉。
        """
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}

        try:
            self._ref_snapshot_id += 1
            self._ref_map.clear()

            dom_result = await self._stage1_dom_scan(page, focus_selector=focus_selector)
            if not dom_result.get("success"):
                return dom_result

            elements = dom_result["elements"]
            login_detected = dom_result.get("login_form_detected", False)


            dialog_count = dom_result.get("dialog_element_count", 0)
            if dialog_count > 0:
                print(f"📝 [空间感知DOM] 纯文本模式: DOM 扫描完成 "
                      f"(弹窗层 {dialog_count} 个元素已优先保留)")
            elif focus_selector:
                print(f"📝 [空间感知DOM] 聚焦模式: 仅扫描 '{focus_selector}' 内元素")
            else:
                print("📝 [空间感知DOM] 纯文本模式: DOM 扫描完成，跳过截图")

            # ★★★ 空间感知DOM: 将 _box 转为可读 position ★★★
            if self.som_enabled:
                for ref_key in list(elements.keys()):
                    box = elements[ref_key].get("_box")
                    if box:
                        x, y, w, h = box
                        elements[ref_key]["position"] = f"({x},{y}) {w}x{h}"
                        del elements[ref_key]["_box"]
            else:

                for ref_key in list(elements.keys()):
                    if "_box" in elements[ref_key]:
                        del elements[ref_key]["_box"]
                print("🧪 [消融] 空间感知DOM 空间字段已关闭")

            type_counts = {}
            for info in elements.values():
                r = info.get("role", "other")
                type_counts[r] = type_counts.get(r, 0) + 1

            hints = []

            search_inputs = [
                ref for ref, info in elements.items()
                if info.get("role", "").startswith("input_")
                and any(kw in info.get("name", "").lower()
                        for kw in ["搜索", "search", "查询", "输入", "检索",
                                   "关键", "keyword", "query", "filter",
                                   "回车"])
            ]

            # ★★★ v4.4 强制规则: 搜索框永远用 Enter，不要点击任何按钮 ★★★
            if search_inputs:
                for ref in search_inputs:
                    if ref in elements:
                        old_name = elements[ref].get("name", "")
                        if "回车" not in old_name and "Enter" not in old_name:
                            elements[ref]["name"] = f"{old_name} [⚠️回车搜索,勿点其他按钮]"

                hints.append(
                    f"⚠️ 搜索框 {', '.join(search_inputs)} 必须使用 Enter 键搜索！"
                    f"正确操作: act(ref='{search_inputs[0]}', action_type='fill', text='关键词') "
                    f"然后 act(ref='{search_inputs[0]}', action_type='press', key='Enter')。"
                    f"严禁点击搜索框旁边的任何图标或按钮，它们可能是外部链接！"
                )

            nav_with_dropdown = [
                ref for ref, info in elements.items()
                if info.get("role") in ("nav_item", "link")
                and not info.get("href")
            ]
            if nav_with_dropdown:
                hints.append(
                    f"💡 导航项 {', '.join(nav_with_dropdown[:3])} 可能有下拉菜单，"
                    f"使用 act(ref='...', action_type='hover') 展开后再 snapshot 查看子菜单。"
                )


            if not self.som_enabled:
                for ref_key in list(elements.keys()):
                    for field in ("context", "has_bg", "spatial_hint",
                                  "large_text", "bold", "visibility", "position",
                                  "row_context", "column"):
                        elements[ref_key].pop(field, None)
                print("🧪 [消融] 空间感知DOM 全部增强字段已清除 (position/context/has_bg/spatial_hint/visibility/row_context/column 等)")

            # ★ v7.1: 从 DOM 结果中获取弹窗配额信息
            dialog_count = dom_result.get("dialog_element_count", 0)
            page_count = dom_result.get("page_element_count", 0)

            focus_mode = bool(focus_selector)
            focus_msg = f" (聚焦模式: {focus_selector})" if focus_mode else ""
            dialog_msg = f" ⚠️ 弹窗/浮层内 {dialog_count} 个元素已优先保留。" if dialog_count > 0 else ""

            result = {
                "success": True,
                "elements": elements,
                "total_count": len(elements),
                "type_counts": type_counts,
                "url": page.url,
                "title": await page.title(),
                "login_form_detected": login_detected,
                "screenshot_path": None,
                "raw_screenshot_path": None,
                "layout_summary": self._generate_layout_summary(elements) if self.som_enabled else "",
                "message": (
                    f"[快照] 扫描完成: {len(elements)} 个元素，纯文本模式。"
                    + focus_msg + dialog_msg
                    + (" 🔑 检测到登录表单。" if login_detected else "")
                ),
            }

            state_key = self._page_state_key(page)
            state_signature = self._build_state_signature(
                result["url"], result["title"], elements
            )
            previous_signature = self._page_state_signatures.get(state_key)
            result["state_signature"] = state_signature
            result["state_changed"] = (
                previous_signature is None or previous_signature != state_signature
            )
            if previous_signature:
                result["previous_state_signature"] = previous_signature
            self._page_state_signatures[state_key] = state_signature

            # ★ v7.1: 聚焦模式提示
            if focus_mode:
                result["focus_selector"] = focus_selector
                result["focus_mode"] = True

            if hints:
                result["interaction_hints"] = hints
                result["message"] += "\n" + "\n".join(hints)

            # ★ 滑块验证码自动检测
            try:
                slider_detected = await page.evaluate("""() => {
                    const sliderSelectors = [
                        '.slider-move-btn', '.sliderMoveBtn', '.slide-btn',
                        '.tc-slider-normal', '#tcaptcha_drag_thumb',
                        '.yidun_slider', '[class*="slider-btn"]',
                        '[class*="slider-handle"]', '[class*="drag-btn"]',
                        '[class*="verify-move-block"]',
                    ];
                    for (const sel of sliderSelectors) {
                        const el = document.querySelector(sel);
                        if (el) {
                            const s = window.getComputedStyle(el);
                            if (s.display !== 'none' && s.visibility !== 'hidden') return true;
                        }
                    }
                    return false;
                }""")
                if slider_detected:
                    result["slider_captcha_detected"] = True
                    result["captcha_hint"] = (
                        "Slider CAPTCHA detected. Use browser(action='slide_captcha') "
                        "or captcha_solve(captcha_type='slider') to handle it automatically."
                    )
            except Exception:
                pass

            return result

        except Exception as e:
            return {"success": False, "error": f"Snapshot 失败: {str(e)}"}

    async def _stage1_dom_scan(self, page, focus_selector: Optional[str] = None) -> Dict[str, Any]:
        try:
            script = r"""(focusSel) => {
                const vw = window.innerWidth, vh = window.innerHeight;
                const scanRoot = focusSel
                    ? (document.querySelector(focusSel) || document)
                    : document;
                const isFocusMode = (scanRoot !== document);

                function smartText(el) {
                    // ★★★ v6.2: 深度隐式状态探测 — 从多源推断元素语义 ★★★

                    // 辅助: 从图标 class / SVG <use> / data-icon 推断语义
                    function iconHint(container) {
                        // 1. 传统图标 class 匹配
                        const icons = container.querySelectorAll(
                            '[class*="icon"], i, span.fa, svg, [class*="fa-"], [class*="glyphicon"], [class*="iconfont"], [class*="anticon"]'
                        );
                        const iconMap = [
                            [/down|下载|download/, '[下载]'],
                            [/search|搜索|magnif/, '[搜索]'],
                            [/close|关闭|clear|清除|times|x-mark/, '[关闭]'],
                            [/menu|菜单|bars|hamburger/, '[菜单]'],
                            [/check|勾选|tick/, '[勾选]'],
                            [/arrow-right|chevron-right|next|下一/, '[下一步]'],
                            [/arrow-left|chevron-left|prev|上一/, '[上一步]'],
                            [/arrow|箭头/, '[箭头]'],
                            [/user|用户|person|account|avatar/, '[用户]'],
                            [/edit|编辑|pencil|pen|modify/, '[编辑]'],
                            [/delete|删除|trash|remove|recycle/, '[删除]'],
                            [/view|查看|eye|preview|detail|visible/, '[查看]'],
                            [/cart|购物|shop|basket/, '[购物车]'],
                            [/upload|上传/, '[上传]'],
                            [/share|分享/, '[分享]'],
                            [/copy|复制|clipboard/, '[复制]'],
                            [/play|播放/, '[播放]'],
                            [/pause|暂停/, '[暂停]'],
                            [/stop|停止/, '[停止]'],
                            [/setting|设置|gear|cog|config/, '[设置]'],
                            [/info|信息|about|circle-info/, '[信息]'],
                            [/add|新增|plus|create/, '[新增]'],
                            [/refresh|刷新|reload|sync|rotate/, '[刷新]'],
                            [/save|保存|floppy/, '[保存]'],
                            [/filter|筛选|funnel/, '[筛选]'],
                            [/sort|排序/, '[排序]'],
                            [/expand|展开/, '[展开]'],
                            [/collapse|收起|fold/, '[收起]'],
                            [/link|链接|external/, '[外链]'],
                            [/calendar|日历|date/, '[日期]'],
                            [/clock|时间|time/, '[时间]'],
                            [/map|地图|location|位置|pin/, '[位置]'],
                            [/file|文件|document|doc/, '[文件]'],
                            [/folder|文件夹/, '[文件夹]'],
                            [/lock|锁定|locked/, '[锁定]'],
                            [/unlock|解锁/, '[解锁]'],
                            [/star|收藏|favorite/, '[收藏]'],
                            [/heart|喜欢|like/, '[喜欢]'],
                            [/bell|通知|notification/, '[通知]'],
                            [/print|打印/, '[打印]'],
                            [/help|帮助|question/, '[帮助]'],
                        ];
                        for (const ic of icons) {
                            // class 匹配
                            const cn = (typeof ic.className === 'string'
                                ? ic.className : '').toLowerCase();
                            for (const [pat, label] of iconMap) {
                                if (pat.test(cn)) return label;
                            }
                            // ★ SVG <use xlink:href="#icon-xxx"> 匹配
                            if (ic.tagName.toLowerCase() === 'svg') {
                                const use = ic.querySelector('use');
                                if (use) {
                                    const href = (use.getAttribute('xlink:href')
                                        || use.getAttribute('href') || '').toLowerCase();
                                    for (const [pat, label] of iconMap) {
                                        if (pat.test(href)) return label;
                                    }
                                }
                                // ★ SVG 自身的 aria-label
                                const svgLabel = (ic.getAttribute('aria-label') || '').toLowerCase();
                                if (svgLabel) {
                                    for (const [pat, label] of iconMap) {
                                        if (pat.test(svgLabel)) return label;
                                    }
                                }
                            }
                            // ★ data-icon 属性
                            const dataIcon = (ic.getAttribute('data-icon')
                                || ic.getAttribute('data-type') || '').toLowerCase();
                            if (dataIcon) {
                                for (const [pat, label] of iconMap) {
                                    if (pat.test(dataIcon)) return label;
                                }
                            }
                        }
                        return '';
                    }

                    // 辅助: 从元素属性多源聚合推断语义
                    function attrHint(elem) {
                        const cn = (typeof elem.className === 'string'
                            ? elem.className : '').toLowerCase();
                        const ttl = (elem.title || '').trim();
                        // ★ 扩展 data-* 属性检测范围
                        const dataAttrs = [
                            'data-action', 'data-original-title', 'data-tooltip',
                            'data-tip', 'data-content', 'data-label', 'data-name',
                            'data-operation', 'data-command', 'data-role',
                        ];
                        let dtCombined = '';
                        for (const attr of dataAttrs) {
                            const v = elem.getAttribute(attr);
                            if (v) dtCombined += ' ' + v.toLowerCase();
                        }
                        const ariaL = (elem.getAttribute('aria-label') || '').toLowerCase();
                        const combined = cn + ' ' + ttl.toLowerCase() + dtCombined + ' ' + ariaL;

                        // ★ 如果 title 本身就是一个有意义的短语, 优先直接返回 title
                        if (ttl && ttl.length >= 2 && ttl.length <= 30) {
                            return ttl;
                        }
                        // 如果 aria-label 有意义
                        if (ariaL && ariaL.length >= 2 && ariaL.length <= 30 &&
                            !/button|link|icon/.test(ariaL)) {
                            return elem.getAttribute('aria-label');
                        }

                        // 语义关键词匹配
                        const hintMap = [
                            [/download|下载/, '[下载]'], [/delete|删除/, '[删除]'],
                            [/edit|编辑|modify/, '[编辑]'], [/view|查看|preview|detail|详情/, '[查看]'],
                            [/upload|上传/, '[上传]'], [/search|搜索/, '[搜索]'],
                            [/save|保存/, '[保存]'], [/cancel|取消/, '[取消]'],
                            [/confirm|确认|确定/, '[确定]'], [/submit|提交/, '[提交]'],
                            [/reset|重置/, '[重置]'], [/export|导出/, '[导出]'],
                            [/import|导入/, '[导入]'], [/refresh|刷新/, '[刷新]'],
                            [/print|打印/, '[打印]'], [/copy|复制/, '[复制]'],
                            [/filter|筛选/, '[筛选]'], [/sort|排序/, '[排序]'],
                            [/expand|展开/, '[展开]'], [/collapse|收起/, '[收起]'],
                        ];
                        for (const [pat, label] of hintMap) {
                            if (pat.test(combined)) return label;
                        }
                        return '';
                    }

                    // ★★★ v7.2 Fix-1: 优先取直接子文本节点，避免 innerText 递归
                    //   拿到子菜单全部文本导致 >80 字符被丢弃 ★★★
                    let directText = '';
                    for (const child of el.childNodes) {
                        if (child.nodeType === 3) { // TEXT_NODE
                            const ct = child.textContent.trim();
                            if (ct) directText += (directText ? ' ' : '') + ct;
                        }
                    }
                    directText = directText.replace(/\s+/g, ' ').trim();

                    // 如果直接子文本有意义 (2-80字符), 优先使用
                    let t;
                    if (directText && directText.length >= 2 && directText.length <= 80) {
                        t = directText;
                    } else {
                        // fallback 1: innerText
                        t = (el.innerText || '').trim().replace(/\s+/g, ' ');
                        // ★★★ v7.2 追加: Vue SSR 水合延迟兜底 ★★★
                        // Vue/Nuxt SSR 页面在 load 事件时可能尚未完成水合,
                        // innerText 可能为空, 但 textContent 已有内容
                        if (!t || t.length === 0) {
                            t = (el.textContent || '').trim().replace(/\s+/g, ' ');
                        }
                    }

                    // ★ 核心: 如果文本是泛称("操作","按钮"等), 继续深挖语义
                    const ambiguousTexts = [
                        '操作', '按钮', '点击', '链接', '更多', '...',
                        '●', '•', '⋮', '⋯', '︙', '—', '-',
                    ];
                    const isAmbiguous = ambiguousTexts.includes(t)
                        || (t.length <= 2 && /^[\u4e00-\u9fff]+$/.test(t)
                            && !(/下载|搜索|登录|注册|提交|确定|取消|删除|编辑|上传|保存|返回|首页|导出|刷新/.test(t)));

                    if (t && t.length > 0 && t.length < 80 && !isAmbiguous) {
                        const hint = iconHint(el);
                        if (hint && !t.includes(hint.replace(/[\[\]]/g, ''))) {
                            return t + ' ' + hint;
                        }
                        return t;
                    }

                    // 泛称文本或无文本: 多层探测
                    const hint = iconHint(el);
                    if (hint) {
                        return isAmbiguous ? t + ' ' + hint : hint;
                    }

                    const ah = attrHint(el);
                    if (ah) {
                        return isAmbiguous ? t + ' ' + ah : ah;
                    }

                    // ★ 从父元素属性推断 (向上查3层, 比原来多1层)
                    let parent = el.parentElement;
                    for (let d = 0; d < 3 && parent; d++) {
                        const ph = attrHint(parent);
                        if (ph) {
                            return isAmbiguous ? t + ' ' + ph : ph;
                        }
                        // ★ 也检查父元素内的图标
                        if (d === 0) {
                            const parentIcon = iconHint(parent);
                            if (parentIcon) return isAmbiguous ? t + ' ' + parentIcon : parentIcon;
                        }
                        parent = parent.parentElement;
                    }

                    // 备用: title, aria-label, placeholder, value 等
                    t = el.value || el.placeholder || el.title
                        || el.getAttribute('aria-label') || el.alt || '';
                    if (t.trim()) return t.trim().substring(0, 80);

                    // ★★★ v7.2 Fix-1b: textContent 最终兜底 ★★★
                    // Vue SSR/CSR 水合延迟时 innerText 为空但 textContent 有值
                    const tc = (el.textContent || '').trim().replace(/\s+/g, ' ');
                    if (tc && tc.length >= 2 && tc.length <= 80) {
                        return tc;
                    }

                    const tag = el.tagName.toLowerCase();
                    const cls = typeof el.className === 'string'
                        ? el.className.toLowerCase() : '';
                    if ((tag === 'a' || tag === 'button') && /btn/.test(cls))
                        return '[按钮]';
                    return '';
                }

                function getAriaInfo(el) {
                    const info = {};
                    const role = el.getAttribute('role');
                    if (role) info.aria_role = role;
                    const label = el.getAttribute('aria-label');
                    if (label) info.aria_label = label.substring(0, 60);
                    const expanded = el.getAttribute('aria-expanded');
                    if (expanded !== null) info.aria_expanded = expanded;
                    const selected = el.getAttribute('aria-selected');
                    if (selected !== null) info.aria_selected = selected;
                    const checked = el.getAttribute('aria-checked');
                    if (checked !== null) info.aria_checked = checked;
                    const disabled = el.hasAttribute('disabled')
                        || el.getAttribute('aria-disabled') === 'true';
                    if (disabled) info.disabled = true;
                    return info;
                }

                const selectors = [
                    'a[href]', 'button', 'input', 'select', 'textarea',
                    'a:not([href])',
                    '[role="button"]', '[role="link"]', '[role="tab"]',
                    '[role="menuitem"]', '[role="checkbox"]', '[role="radio"]',
                    '[role="switch"]', '[role="slider"]', '[role="combobox"]',
                    '[role="option"]', '[role="treeitem"]', '[role="listbox"]',
                    '[onclick]',
                    '[tabindex="0"]',
                    'li[class*="title"] > a',
                    'li[class*="nav"] > a',
                    'li[class*="menu"] > a',
                    'nav li', 'nav > a', 'nav > div > a',
                    'nav [class*="item"]',
                    '.nav-item', '.nav-link',
                    'header li', 'header [class*="nav"]',
                    '[class*="navbar"] li',
                    '[class*="navbar"] a',
                    '[class*="top-menu"] a',
                    '[class*="top-menu"] li',
                    '[class*="top2"] a',
                    '[class*="top2"] li',
                    '[class*="menu-item"]', '[class*="menu_item"]',
                    '[class*="menu-mod"] a',
                    // ★★★ v7.2 Fix-2: Vue/React SPA 导航项选择器 ★★★
                    '[class*="router-link"]', '[class*="nuxt-link"]',
                    'nav > ul > li > div', 'nav > ul > li > span',
                    'nav > ul > li', 'nav > div > div',
                    'header nav div[class]', 'header nav span[class]',
                    '[class*="el-menu"] > li', '[class*="el-menu-item"]',
                    '[class*="el-submenu"]', '[class*="el-submenu__title"]',
                    '[class*="ant-menu"] > li', '[class*="ant-menu-item"]',
                    '[class*="ant-menu-submenu"]', '[class*="ant-menu-submenu-title"]',
                    '[class*="v-list-item"]', '[class*="v-tab"]',
                    'header [class*="menu"]', 'header [class*="item"]',
                    '[class*="header-nav"] > *', '[class*="header-menu"] > *',
                    '[class*="main-nav"] > *', '[class*="site-nav"] > *',
                    '[class*="dropdown"] > a', '[class*="dropdown"] > button',
                    '[class*="dropdown-item"]',
                    '[class*="btn"]', '[class*="login"]', '[class*="submit"]',
                    '[class*="download"]', '[class*="search"]',
                    '[class*="close"]', '[class*="clear"]',
                    '[class*="page"] a', '[class*="page"] button',
                    '[class*="paginat"] a', '[class*="paginat"] button',
                    '[class*="checkbox"]', '[class*="switch"]',
                    '[class*="toggle"]', '[class*="check-box"]',
                    'img[src*="captcha"]', 'img[src*="verify"]',
                    'img[src*="vcode"]', 'img[src*="checkcode"]',
                    'img[src*="Captcha"]', 'img[src*="CAPTCHA"]',
                    'canvas',
                    '[data-testid]', '[data-action]',
                    '[data-click]', '[data-toggle]',
                    '[data-dismiss]', '[data-target]',
                ].join(', ');

                let allEls = [];
                try {
                    allEls = [...scanRoot.querySelectorAll(selectors)];
                } catch(e) {
                    const selectorList = selectors.split(', ');
                    for (const sel of selectorList) {
                        try {
                            const found = scanRoot.querySelectorAll(sel);
                            found.forEach(el => allEls.push(el));
                        } catch(e2) {}
                    }
                }

                const selectorSet = new Set(allEls);
                // ★★★ v7.2 Fix-3: 提升 cursor:pointer 二次扫描配额
                //   并对 nav/header 区域内的元素不计入配额 ★★★
                const MAX_CURSOR_EXTRA = 50;
                let cursorExtra = 0;

                function isInNavOrHeader(el) {
                    let p = el;
                    for (let d = 0; d < 5 && p; d++) {
                        const tag = p.tagName ? p.tagName.toLowerCase() : '';
                        const cls = (typeof p.className === 'string' ? p.className : '').toLowerCase();
                        if (tag === 'nav' || tag === 'header'
                            || /navbar|nav-bar|top-nav|header-nav|main-nav|site-nav|nav-wrap|nav-container/.test(cls)) {
                            return true;
                        }
                        p = p.parentElement;
                    }
                    return false;
                }

                try {
                    const cursorCandidates = scanRoot.querySelectorAll(
                        'td,tr,p,span,div,li,label,h1,h2,h3,h4,h5,h6,dt,dd,img,svg,i'
                    );
                    for (let i = 0; i < cursorCandidates.length; i++) {
                        const el = cursorCandidates[i];
                        if (selectorSet.has(el)) continue;
                        const rect = el.getBoundingClientRect();
                        if (rect.width < 10 || rect.height < 10) continue;
                        if (rect.bottom < 0 || rect.top > vh || rect.right < 0 || rect.left > vw) continue;
                        const cs = window.getComputedStyle(el);
                        if (cs.cursor !== 'pointer') continue;
                        if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;

                        // ★ v7.2: 直接子文本 + textContent 兜底
                        let directChildText = '';
                        for (const child of el.childNodes) {
                            if (child.nodeType === 3) {
                                const ct = child.textContent.trim();
                                if (ct) directChildText += (directChildText ? ' ' : '') + ct;
                            }
                        }
                        const txt = directChildText
                            || (el.innerText || '').trim()
                            || (el.textContent || '').trim();
                        if (!txt || txt.length > 100) continue;

                        let parentAlready = false;
                        let p = el.parentElement;
                        for (let d = 0; d < 3 && p; d++) {
                            if (selectorSet.has(p)) { parentAlready = true; break; }
                            p = p.parentElement;
                        }
                        if (parentAlready) continue;

                        let childAlready = false;
                        const children = el.querySelectorAll('*');
                        for (let c = 0; c < Math.min(children.length, 10); c++) {
                            if (selectorSet.has(children[c])) { childAlready = true; break; }
                        }
                        if (childAlready) continue;

                        allEls.push(el);
                        selectorSet.add(el);
                        if (!isInNavOrHeader(el)) {
                            cursorExtra++;
                            if (cursorExtra >= MAX_CURSOR_EXTRA) break;
                        }
                    }
                } catch(e) {}

                // ★★★ 第三遍: 验证码图片兜底扫描 ★★★
                // 中国网站验证码 <img> 的 src 往往不含 captcha/verify 等关键词
                // 靠 CSS 选择器匹配不到。反向策略: 找到验证码输入框 → 向上找附近 <img>
                try {
                    const captchaInputs = scanRoot.querySelectorAll(
                        'input[placeholder*="验证码"], input[placeholder*="验证"], '
                        + 'input[placeholder*="captcha"], input[placeholder*="Captcha"], '
                        + 'input[placeholder*="请输入验证"], input[name*="captcha"], '
                        + 'input[name*="vcode"], input[name*="verifyCode"], '
                        + 'input[name*="checkcode"], input[name*="yzm"]'
                    );
                    captchaInputs.forEach(input => {
                        let container = input.parentElement;
                        for (let d = 0; d < 5 && container; d++) {
                            const imgs = container.querySelectorAll('img');
                            let found = false;
                            for (const img of imgs) {
                                if (selectorSet.has(img)) continue;
                                const rect = img.getBoundingClientRect();
                                if (rect.width >= 40 && rect.height >= 15
                                    && rect.width <= 300 && rect.height <= 100) {
                                    allEls.push(img);
                                    selectorSet.add(img);
                                    found = true;
                                }
                            }
                            if (found) break;
                            container = container.parentElement;
                        }
                    });
                } catch(e) {}

                allEls = [...new Set(allEls)];

                const actionable = new Set([
                    'a','button','input','select','textarea'
                ]);
                const elSet = new Set(allEls);
                const removeSet = new Set();
                for (const el of allEls) {
                    if (removeSet.has(el)) continue;
                    let ancestor = el.parentElement;
                    for (let d = 0; d < 4 && ancestor; d++) {
                        if (elSet.has(ancestor) && !removeSet.has(ancestor)) {
                            const elTag = el.tagName.toLowerCase();
                            const aTag = ancestor.tagName.toLowerCase();
                            const elAction = actionable.has(elTag)
                                || el.getAttribute('role') === 'button';
                            const aAction = actionable.has(aTag)
                                || ancestor.getAttribute('role') === 'button';
                            if (elAction && !aAction) removeSet.add(ancestor);
                            else if (!elAction && aAction) removeSet.add(el);
                            else removeSet.add(ancestor);
                            break;
                        }
                        ancestor = ancestor.parentElement;
                    }
                }
                allEls = allEls.filter(el => !removeSet.has(el));

                const results = [];
                let idCounter = 0;

                // ★★★ v7.1: 弹窗感知的双层元素配额 ★★★
                // 问题: 旧方案单一 200 上限, 复杂页面 (如 Earthdata Search) 的
                //       弹窗/面板内元素 (如文件下载链接) 会被页面主体元素挤掉
                // 方案: 分层配额 — dialog 层 50 + page 层 250 = 总上限 300
                //       聚焦模式下不分层, 直接 300 上限
                const MAX_DIALOG = 50;     // 弹窗/浮层专属配额
                const MAX_PAGE = 250;      // 页面主体配额
                const MAX_FOCUS = 300;     // 聚焦模式总配额

                // 检测元素是否在弹窗/浮层/面板内
                function isInDialog(el) {
                    let p = el;
                    for (let d = 0; d < 8 && p; d++) {
                        if (!p.getAttribute) { p = p.parentElement; continue; }
                        const role = (p.getAttribute('role') || '').toLowerCase();
                        const cls = (typeof p.className === 'string' ? p.className : '').toLowerCase();
                        const id = (p.id || '').toLowerCase();
                        const ariaModal = p.getAttribute('aria-modal');
                        const combined = role + ' ' + cls + ' ' + id;
                        if (role === 'dialog' || role === 'alertdialog'
                            || ariaModal === 'true'
                            || /modal|popup|popover|popout|drawer|overlay|dropdown-menu|panel-body|flyout|tooltip-content/.test(combined)) {
                            return true;
                        }
                        // ★ 额外检测: 高 z-index + position:fixed/absolute 的浮层
                        if (d <= 3) {
                            try {
                                const cs = window.getComputedStyle(p);
                                const pos = cs.position;
                                const z = parseInt(cs.zIndex);
                                if ((pos === 'fixed' || pos === 'absolute') && z >= 100) {
                                    const rect = p.getBoundingClientRect();
                                    // 不是全屏遮罩 (太大), 但也不是太小的元素
                                    if (rect.width > 100 && rect.height > 60
                                        && rect.width < vw * 0.95 && rect.height < vh * 0.95) {
                                        return true;
                                    }
                                }
                            } catch(e) {}
                        }
                        p = p.parentElement;
                    }
                    return false;
                }

                // 预分类 + 配额追踪
                var dialogSet;
                var dialogEls, pageEls;
                var dialogCount = 0, pageCount = 0;

                if (isFocusMode) {
                    // 聚焦模式: 不分层
                    dialogSet = new Set();
                    dialogEls = [];
                    pageEls = allEls;
                } else {
                    dialogEls = [];
                    pageEls = [];
                    for (const el of allEls) {
                        if (isInDialog(el)) {
                            dialogEls.push(el);
                        } else {
                            pageEls.push(el);
                        }
                    }
                    // 重排: dialog 元素排前面, 确保优先处理
                    allEls = [...dialogEls, ...pageEls];
                    dialogSet = new Set(dialogEls);
                }

                // 配额检查: 仅判断能否入列, 不递增计数器
                function hasBudget(el) {
                    if (isFocusMode) {
                        return results.length < MAX_FOCUS;
                    }
                    if (dialogSet.has(el)) {
                        return dialogCount < MAX_DIALOG;
                    } else {
                        return pageCount < MAX_PAGE;
                    }
                }

                // 配额消费: 元素通过所有过滤后, 真正入列前调用
                function consumeBudget(el) {
                    if (!isFocusMode) {
                        if (dialogSet.has(el)) {
                            dialogCount++;
                        } else {
                            pageCount++;
                        }
                    }
                }

                allEls.forEach(el => {
                    if (!hasBudget(el)) return;

                    const rect = el.getBoundingClientRect();
                    if (rect.width < 5 || rect.height < 5) return;
                    if (rect.bottom < -100 || rect.top > vh + 100) return;

                    const style = window.getComputedStyle(el);
                    if (style.display === 'none'
                        || style.visibility === 'hidden'
                        || style.opacity === '0') return;

                    const tag = el.tagName.toLowerCase();
                    const text = smartText(el);
                    const href = el.getAttribute('href') || '';
                    const type = el.getAttribute('type') || '';
                    const src = el.getAttribute('src') || '';
                    const ariaInfo = getAriaInfo(el);
                    const cls = typeof el.className === 'string'
                        ? el.className.toLowerCase() : '';
                    const hasOnclick = el.hasAttribute('onclick');
                    const cursorStyle = style.cursor;

                    const isCursorClickable = (cursorStyle === 'pointer');
                    if (!text && !href && !ariaInfo.aria_label && !hasOnclick
                        && !isCursorClickable
                        && tag !== 'input' && tag !== 'select'
                        && tag !== 'textarea' && tag !== 'img'
                        && tag !== 'canvas') return;

                    el.setAttribute('geo-id', idCounter);

                    let elemType = 'button';
                    if (tag === 'a') elemType = 'link';
                    if (tag === 'input') elemType = 'input_' + (type || 'text');
                    if (tag === 'select') elemType = 'dropdown';
                    if (tag === 'textarea') elemType = 'textarea';

                    if (tag === 'img') {
                        const srcLower = src.toLowerCase();
                        if (/captcha|verify|vcode|checkcode|yzm|yanzheng/.test(srcLower)) {
                            elemType = 'captcha_image';
                        } else {
                            // ★ 兜底: 如果这个 img 是通过验证码输入框反向扫描加进来的，也标记为 captcha_image
                            const nearbyInput = el.closest && el.closest('div,td,span,form');
                            if (nearbyInput) {
                                const ci = nearbyInput.querySelector(
                                    'input[placeholder*="验证码"], input[placeholder*="验证"], '
                                    + 'input[name*="captcha"], input[name*="vcode"], '
                                    + 'input[name*="verifyCode"], input[name*="checkcode"]'
                                );
                                if (ci && rect.width >= 40 && rect.height >= 15
                                    && rect.width <= 300 && rect.height <= 100) {
                                    elemType = 'captcha_image';
                                } else {
                                    elemType = 'image';
                                }
                            } else {
                                elemType = 'image';
                            }
                        }
                    }
                    if (tag === 'canvas') elemType = 'image';

                    if (/checkbox|check-box/.test(cls)
                        || type === 'checkbox'
                        || ariaInfo.aria_role === 'checkbox') {
                        elemType = 'checkbox';
                    }

                    if (tag === 'li' && !href) {
                        const parentTag = el.parentElement?.tagName?.toLowerCase();
                        const parentCls = typeof el.parentElement?.className === 'string'
                            ? el.parentElement.className.toLowerCase() : '';
                        if (parentTag === 'nav' || parentTag === 'ul'
                            || /nav|menu/.test(parentCls)) {
                            elemType = 'nav_item';
                        }
                    }

                    if (isCursorClickable && elemType === 'button'
                        && !hasOnclick && !href
                        && !['a', 'button', 'input', 'select', 'textarea'].includes(tag)) {
                        if (tag === 'td' || tag === 'tr') {
                            elemType = 'clickable_cell';
                        } else if (tag === 'p' || tag === 'span' || tag === 'div'
                                   || tag === 'label' || tag === 'li') {
                            const textDecor = style.textDecoration || style.textDecorationLine || '';
                            const color = style.color || '';
                            if (/underline/.test(textDecor)
                                || /rgb\(0,\s*0,\s*(238|255)\)|#00[0-9a-f]{1,4}|blue/i.test(color)) {
                                elemType = 'clickable_link';
                            } else if (/btn|button|submit|download/.test(cls)) {
                                elemType = 'button';
                            } else if (/tab|menu|nav/.test(cls)) {
                                elemType = 'nav_item';
                            } else {
                                elemType = 'clickable_text';
                            }
                        } else if (tag === 'img' || tag === 'svg' || tag === 'i') {
                            elemType = 'clickable_icon';
                        } else {
                            elemType = 'clickable';
                        }
                    }

                    if (ariaInfo.aria_role) {
                        const roleMap = {
                            'checkbox': 'checkbox', 'radio': 'radio',
                            'tab': 'tab', 'switch': 'switch',
                            'slider': 'slider', 'combobox': 'combobox',
                            'menuitem': 'menuitem', 'option': 'option',
                            'treeitem': 'treeitem',
                        };
                        if (roleMap[ariaInfo.aria_role]) {
                            elemType = roleMap[ariaInfo.aria_role];
                        }
                    }

                    const info = {
                        tag, type: elemType,
                        text: text || ariaInfo.aria_label || tag,
                    };

                    // ★★★ v7.2 Fix-C: 为纯图标推断的名称追加行内上下文 ★★★
                    // 问题: 页面上多个 [下载] 按钮名称完全相同, LLM 无法区分
                    // 方案: 如果名称是图标推断 (以 [ 开头), 搜索最近的兄弟/父级文本作为后缀
                    if (info.text && info.text.startsWith('[') && info.text.endsWith(']')) {
                        let siblingCtx = '';
                        // 策略1: 向上查3层父容器, 取除自身外的兄弟文本
                        const parent = el.parentElement;
                        if (parent) {
                            let container = parent;
                            for (let d = 0; d < 3 && container; d++) {
                                let containerText = '';
                                for (const child of container.childNodes) {
                                    if (child === el) continue;
                                    if (child.nodeType === 3) {
                                        const ct = child.textContent.trim();
                                        if (ct && ct.length >= 2) containerText += ct + ' ';
                                    } else if (child.nodeType === 1 && child !== el) {
                                        let childDirect = '';
                                        for (const gc of child.childNodes) {
                                            if (gc.nodeType === 3) {
                                                const gt = gc.textContent.trim();
                                                if (gt) childDirect += gt + ' ';
                                            }
                                        }
                                        if (childDirect.trim().length >= 2 && childDirect.trim().length <= 60) {
                                            containerText += childDirect.trim() + ' ';
                                        }
                                    }
                                }
                                containerText = containerText.trim();
                                if (containerText.length >= 2 && containerText.length <= 80) {
                                    siblingCtx = containerText.substring(0, 40);
                                    break;
                                }
                                container = container.parentElement;
                            }
                        }
                        // 策略2: 在 row/item 容器内取同行文本
                        if (!siblingCtx) {
                            const row = el.closest('tr, [class*="row"], [class*="item"], [class*="file"]');
                            if (row) {
                                const rowText = (row.innerText || '').trim().replace(/\s+/g, ' ');
                                const cleaned = rowText.replace(/\[.*?\]/g, '').trim();
                                if (cleaned.length >= 4 && cleaned.length <= 120) {
                                    siblingCtx = cleaned.substring(0, 40);
                                }
                            }
                        }
                        if (siblingCtx) {
                            info.text = info.text + ' \u2190 ' + siblingCtx;
                        }
                    }

                    if (href && !href.startsWith('javascript:'))
                        info.href = href.substring(0, 120);
                    if (type) info.input_type = type;
                    if (src && elemType === 'captcha_image')
                        info.captcha_src = src.substring(0, 200);

                    if (ariaInfo.aria_expanded !== undefined)
                        info.expanded = ariaInfo.aria_expanded;
                    if (ariaInfo.aria_selected !== undefined)
                        info.selected = ariaInfo.aria_selected;
                    if (ariaInfo.aria_checked !== undefined)
                        info.checked = ariaInfo.aria_checked;
                    if (ariaInfo.disabled)
                        info.disabled = true;

                    // ★★★ v6.2 表格语义增强: row_context + column ★★★
                    let tr = el.closest('tr');
                    if (tr) {
                        const tds = tr.querySelectorAll('td, th');
                        const cellTexts = [];
                        let elColIdx = -1;
                        for (let c = 0; c < tds.length && cellTexts.length < 10; c++) {
                            if (tds[c].contains(el)) { elColIdx = c; continue; } // 跳过自身所在单元格
                            const ct = (tds[c].innerText || '').trim().replace(/\s+/g, ' ').substring(0, 50);
                            if (ct) cellTexts.push(ct);
                        }
                        if (cellTexts.length > 0) {
                            info.row_context = cellTexts.join(' | ').substring(0, 250);
                        }
                        // 提取对应列的表头 (多策略)
                        if (elColIdx >= 0) {
                            try {
                                const table = tr.closest('table');
                                if (table) {
                                    let headerRow = null;
                                    // 策略1: 从 thead 获取
                                    const thead = table.querySelector('thead');
                                    if (thead) {
                                        // 取 thead 最后一行 (有些表格有多行表头, 最后一行最具体)
                                        const headRows = thead.querySelectorAll('tr');
                                        headerRow = headRows[headRows.length - 1] || headRows[0];
                                    }
                                    // 策略2: 如果没有 thead, 取首行且包含 th 的行
                                    if (!headerRow) {
                                        const firstRow = table.querySelector('tr');
                                        if (firstRow && firstRow.querySelector('th')) {
                                            headerRow = firstRow;
                                        }
                                    }
                                    // 策略3: 如果还是没有, 取首行 (假定为表头)
                                    if (!headerRow) {
                                        headerRow = table.querySelector('tr');
                                    }
                                    if (headerRow && headerRow !== tr) {
                                        const ths = headerRow.querySelectorAll('th, td');
                                        // ★ 考虑 colspan: 通过累加 colspan 映射到逻辑列号
                                        let logicCol = 0;
                                        for (let hi = 0; hi < ths.length; hi++) {
                                            const span = parseInt(ths[hi].getAttribute('colspan')) || 1;
                                            if (elColIdx >= logicCol && elColIdx < logicCol + span) {
                                                const colText = (ths[hi].innerText || '').trim().replace(/\s+/g, ' ').substring(0, 50);
                                                if (colText) info.column = colText;
                                                break;
                                            }
                                            logicCol += span;
                                        }
                                    }
                                }
                            } catch(e) {}
                        }
                    }

                    if (rect.top >= 0 && rect.bottom <= vh) {
                        info.visibility = 'visible';
                    } else if (rect.bottom < 0) {
                        info.visibility = 'above_viewport';
                    } else if (rect.top > vh) {
                        info.visibility = 'below_viewport';
                    } else {
                        info.visibility = 'partial';
                    }

                    info.box = [
                        Math.round(rect.x), Math.round(rect.y),
                        Math.round(rect.width), Math.round(rect.height)
                    ];

                    // ★★★ 空间感知DOM增强: 祖先上下文 (供纯文本模型定位) ★★★
                    try {
                        let ancestors = [];
                        let p = el.parentElement;
                        for (let d = 0; d < 4 && p; d++) {
                            const pTag = p.tagName.toLowerCase();
                            const pRole = p.getAttribute('role') || '';
                            const pCls = (typeof p.className === 'string'
                                ? p.className : '').toLowerCase();
                            const pId = (p.id || '').toLowerCase();
                            const combined = pRole + ' ' + pCls + ' ' + pTag + ' ' + pId;
                            if (/dialog|modal|popup|popover|drawer|overlay/.test(combined)) {
                                ancestors.push('dialog');
                            } else if (/form/.test(pTag) || /form/.test(pRole)) {
                                ancestors.push('form');
                            } else if (/nav|navbar|sidebar|menu/.test(combined)) {
                                ancestors.push('nav');
                            } else if (/header/.test(pTag) || /header|banner/.test(combined)) {
                                ancestors.push('header');
                            } else if (/footer/.test(pTag) || /footer|contentinfo/.test(combined)) {
                                ancestors.push('footer');
                            } else if (/main|content|article/.test(combined)) {
                                ancestors.push('main');
                            } else if (/table|grid/.test(combined)) {
                                ancestors.push('table');
                            } else if (/toolbar/.test(combined)) {
                                ancestors.push('toolbar');
                            }
                            p = p.parentElement;
                        }
                        if (ancestors.length > 0) {
                            // 去重并保留从内到外的顺序
                            info.context = [...new Set(ancestors)].join('>');
                        }
                    } catch(e) {}

                    // ★★★ 空间感知DOM增强: 视觉线索 (颜色/字号) ★★★
                    try {
                        const bgColor = style.backgroundColor;
                        const fontSize = parseInt(style.fontSize);
                        const fontWeight = parseInt(style.fontWeight) || (style.fontWeight === 'bold' ? 700 : 400);
                        if (bgColor && bgColor !== 'rgba(0, 0, 0, 0)'
                            && bgColor !== 'transparent' && bgColor !== 'rgb(255, 255, 255)') {
                            // 检测醒目按钮 (非白非透明背景)
                            info.has_bg = true;
                        }
                        if (fontSize > 18) info.large_text = true;
                        if (fontWeight >= 700) info.bold = true;
                    } catch(e) {}

                    consumeBudget(el);
                    results.push({idx: idCounter, info});
                    idCounter++;
                });

                // ★★★ v6.2 Second-pass: 计算相对拓扑 spatial_hint ★★★
                // 收集地标元素 (搜索框、登录输入框、主按钮、下载按钮)
                const landmarks = [];
                for (const r of results) {
                    const t = r.info.type || '';
                    const n = (r.info.text || '').toLowerCase();
                    if (/input_/.test(t) && /搜索|search|查询|keyword|query|filter/.test(n)) {
                        landmarks.push({label: '搜索框', box: r.info.box, idx: r.idx, priority: 1});
                    } else if (/input_/.test(t) && /用户|user|login|email|account/.test(n)) {
                        landmarks.push({label: '用户名输入框', box: r.info.box, idx: r.idx, priority: 2});
                    } else if (/input_password/.test(t)) {
                        landmarks.push({label: '密码输入框', box: r.info.box, idx: r.idx, priority: 2});
                    } else if (t === 'button' && r.info.has_bg && /登录|login|sign.?in|提交|submit/.test(n)) {
                        landmarks.push({label: n.substring(0, 10) + '按钮', box: r.info.box, idx: r.idx, priority: 3});
                    } else if ((t === 'button' || t === 'link') && /下载|download/.test(n)) {
                        landmarks.push({label: '下载按钮', box: r.info.box, idx: r.idx, priority: 3});
                    } else if (t === 'dropdown' || t === 'combobox') {
                        const dropName = (r.info.text || '').substring(0, 10);
                        if (dropName) landmarks.push({label: dropName + '下拉框', box: r.info.box, idx: r.idx, priority: 4});
                    }
                }
                // 只在地标数量合理时计算 (太多则意义不大)
                if (landmarks.length > 0 && landmarks.length <= 8) {
                    // 按优先级排序, 只取前5个最重要的地标
                    landmarks.sort((a, b) => a.priority - b.priority);
                    const topLandmarks = landmarks.slice(0, 5);

                    for (const r of results) {
                        if (!r.info.box) continue;
                        const [ex, ey, ew, eh] = r.info.box;
                        const eCx = ex + ew / 2, eCy = ey + eh / 2;

                        let bestHint = '', bestDist = Infinity;
                        for (const lm of topLandmarks) {
                            if (lm.idx === r.idx) continue;
                            const [lx, ly, lw, lh] = lm.box;
                            const lCx = lx + lw / 2, lCy = ly + lh / 2;
                            const dx = eCx - lCx, dy = eCy - lCy;
                            const dist = Math.sqrt(dx * dx + dy * dy);
                            if (dist > 500 || dist >= bestDist) continue;

                            // ★ 更精确的方向判断: 用角度而非简单阈值
                            let rel = '';
                            const absDx = Math.abs(dx), absDy = Math.abs(dy);
                            if (absDy < lh * 0.8 && absDx > 10) {
                                // 近似同行
                                rel = dx > 0 ? '右侧' : '左侧';
                            } else if (absDx < lw * 1.5 && absDy > 10) {
                                // 近似同列
                                rel = dy > 0 ? '下方' : '上方';
                            } else if (absDx > 10 && absDy > 10) {
                                // 对角方向
                                const hDir = dx > 0 ? '右' : '左';
                                const vDir = dy > 0 ? '下' : '上';
                                rel = vDir + hDir + '方';
                            }
                            if (rel) {
                                bestHint = '位于[' + lm.label + ']的' + rel;
                                bestDist = dist;
                            }
                        }
                        if (bestHint) r.info.spatial_hint = bestHint;
                    }
                }

                return JSON.stringify({
                    elements: results,
                    total: results.length,
                    dialog_element_count: dialogCount,
                    page_element_count: pageCount,
                    focus_mode: isFocusMode
                });
            }"""

            result_str = await page.evaluate(script, focus_selector)
            parsed = json.loads(result_str)
            raw_elements = parsed.get("elements", [])

            elements = {}
            for item in raw_elements:
                idx = item["idx"]
                info = item["info"]
                ref_key = f"e{idx + 1}"

                elem_info = {
                    "ref": ref_key,
                    "role": info.get("type", "other"),
                    "name": info.get("text", ""),
                }
                if info.get("href"):
                    elem_info["href"] = info["href"]
                if info.get("input_type"):
                    elem_info["input_type"] = info["input_type"]
                if info.get("captcha_src"):
                    elem_info["captcha_src"] = info["captcha_src"]
                if info.get("expanded") is not None:
                    elem_info["expanded"] = info["expanded"]
                if info.get("selected") is not None:
                    elem_info["selected"] = info["selected"]
                if info.get("checked") is not None:
                    elem_info["checked"] = info["checked"]
                if info.get("disabled"):
                    elem_info["disabled"] = True
                if info.get("visibility"):
                    elem_info["visibility"] = info["visibility"]
                if info.get("row_context"):
                    elem_info["row_context"] = info["row_context"]
                if info.get("column"):
                    elem_info["column"] = info["column"]
                # ★★★ 空间感知DOM增强字段 ★★★
                if info.get("context"):
                    elem_info["context"] = info["context"]
                if info.get("has_bg"):
                    elem_info["has_bg"] = True
                if info.get("large_text"):
                    elem_info["large_text"] = True
                if info.get("bold"):
                    elem_info["bold"] = True
                if info.get("spatial_hint"):
                    elem_info["spatial_hint"] = info["spatial_hint"]
                if "box" in info:
                    elem_info["_box"] = info["box"]

                ref_map_entry = {
                    "role": info.get("type", "other"),
                    "name": info.get("text", ""),
                    "snapshot_id": self._ref_snapshot_id,
                    "_geo_id": idx,
                    "_source": "dom_scan",
                }
                # ★ 同时存坐标，供 slide_captcha 等工具直接用已知坐标操作，
                #   避免动态组件重绘后 geo-id locator 失效导致 bounding_box 超时
                if "box" in info:
                    ref_map_entry["_box"] = info["box"]  # [x, y, w, h]
                self._ref_map[ref_key] = ref_map_entry
                elements[ref_key] = elem_info

            type_counts = {}
            for info in elements.values():
                r = info.get("role", "other")
                type_counts[r] = type_counts.get(r, 0) + 1
            has_login = (
                type_counts.get("input_text", 0) > 0
                and type_counts.get("input_password", 0) > 0
            )

            return {
                "success": True,
                "elements": elements,
                "login_form_detected": has_login,
                # ★ v7.1: 弹窗配额统计
                "dialog_element_count": parsed.get("dialog_element_count", 0),
                "page_element_count": parsed.get("page_element_count", 0),
            }

        except Exception as e:
            return {"success": False, "error": f"DOM 扫描失败: {str(e)}"}

    async def _stage2_capture_screenshot(self, page) -> Optional[str]:
        try:
            filename = f"snapshot_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.png"
            save_dir = self.download_dir / "screenshot"
            save_dir.mkdir(parents=True, exist_ok=True)
            save_path = str(save_dir / filename)
            await page.screenshot(path=save_path, full_page=False)
            return save_path
        except Exception as e:
            print(f"⚠️ [Stage2] 截图捕获失败: {e}")
            return None

    def _stage3_render_som(self, image_path: str,
                           elements: Dict[str, Any]) -> str:
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError:
            print("⚠️ 未安装 Pillow，pip install Pillow")
            return image_path

        try:
            img = Image.open(image_path).convert("RGBA")
            overlay = Image.new("RGBA", img.size, (255, 255, 255, 0))
            draw = ImageDraw.Draw(overlay)

            font_large = None
            font_small = None
            try:
                font_large = ImageFont.truetype(
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 16)
                font_small = ImageFont.truetype(
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 12)
            except Exception:
                try:
                    font_large = ImageFont.truetype("arial.ttf", 16)
                    font_small = ImageFont.truetype("arial.ttf", 12)
                except Exception:
                    font_large = ImageFont.load_default()
                    font_small = font_large

            to_mark = []
            for ref, info in elements.items():
                box = info.get("_box")
                if not box:
                    continue
                vis = info.get("visibility", "visible")
                if vis in ("above_viewport", "below_viewport"):
                    continue
                x, y, w, h = box
                if w < 3 or h < 3:
                    continue
                to_mark.append((ref, x, y, w, h))

            placed_labels = []

            def find_label_pos(x, y, w, h, tw, th):
                candidates = [
                    (max(0, x - 2), max(0, y - th - 4)),
                    (x + w + 2, max(0, y)),
                    (max(0, x - 2), y + h + 2),
                    (max(0, x - tw - 4), max(0, y)),
                ]
                for lx, ly in candidates:
                    lr = (lx, ly, lx + tw + 4, ly + th + 4)
                    overlap = False
                    for pr in placed_labels:
                        if (lr[0] < pr[2] and lr[2] > pr[0]
                                and lr[1] < pr[3] and lr[3] > pr[1]):
                            overlap = True
                            break
                    if not overlap:
                        return lx, ly
                return max(0, x - 2), max(0, y - th - 4)

            for ref, x, y, w, h in to_mark:
                draw.rectangle(
                    [x - 1, y - 1, x + w + 1, y + h + 1],
                    outline=(255, 0, 0, 200), width=2,
                )

                font = font_large if (w > 30 and h > 15) else font_small
                label = f" {ref} "

                try:
                    bbox = draw.textbbox((0, 0), label, font=font)
                    tw = bbox[2] - bbox[0]
                    th = bbox[3] - bbox[1]
                except Exception:
                    tw, th = 28, 14

                lx, ly = find_label_pos(x, y, w, h, tw, th)

                draw.rectangle(
                    [lx, ly, lx + tw + 2, ly + th + 4],
                    fill=(220, 30, 30, 230),
                )
                draw.text(
                    (lx + 1, ly + 1), label,
                    fill=(255, 255, 255, 255), font=font,
                )

                placed_labels.append((lx, ly, lx + tw + 2, ly + th + 4))

            out_img = Image.alpha_composite(img, overlay).convert("RGB")

            out_dir = Path(image_path).parent / "som"
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = str(out_dir / Path(image_path).name)
            out_img.save(out_path, format="PNG")
            return out_path

        except Exception as e:
            print(f"⚠️ [Stage3] 空间感知DOM 渲染失败: {e}")
            return image_path

    # ==================== ★ 空间感知DOM: 页面布局摘要 ★ ====================

    def _generate_layout_summary(self, elements: Dict[str, Any]) -> str:
        """生成页面布局的文本描述，为纯文本模型提供空间理解"""
        if not elements:
            return ""

        # 按视口区域分组
        regions = {
            "顶部导航区(y<150)": [],
            "页面主体(150<y<800)": [],
            "页面底部(y>800)": [],
        }
        dialog_elements = []
        nav_elements = []
        form_elements = []

        for ref, info in elements.items():
            pos_str = info.get("position", "")
            context = info.get("context", "")
            role = info.get("role", "")

            # 解析 position "(x,y) wxh"
            y = -1
            if pos_str:
                try:
                    coords = pos_str.split(")")[0].replace("(", "")
                    y = int(coords.split(",")[1])
                except (IndexError, ValueError):
                    pass

            # 按语义上下文分组
            if "dialog" in context:
                dialog_elements.append(ref)
                continue
            if "nav" in context or "header" in context:
                nav_elements.append(ref)
            if "form" in context:
                form_elements.append(ref)

            # 按垂直位置分组
            if y >= 0:
                if y < 150:
                    regions["顶部导航区(y<150)"].append(ref)
                elif y < 800:
                    regions["页面主体(150<y<800)"].append(ref)
                else:
                    regions["页面底部(y>800)"].append(ref)

        # 构建摘要
        parts = []

        if dialog_elements:
            parts.append(f"⚠️ 弹窗/对话框内元素: {', '.join(dialog_elements[:8])}")

        for region_name, refs in regions.items():
            if not refs:
                continue
            # 统计该区域内的角色分布
            role_counts = {}
            for r in refs:
                role = elements[r].get("role", "other")
                role_counts[role] = role_counts.get(role, 0) + 1
            role_desc = ", ".join(f"{v}个{k}" for k, v in sorted(
                role_counts.items(), key=lambda x: -x[1]
            )[:5])
            parts.append(f"{region_name}: {len(refs)}个元素 ({role_desc})")

        if form_elements:
            parts.append(f"表单区域包含: {', '.join(form_elements[:6])}")

        # ★★★ v7.2 Fix-4: 显式列出导航栏元素名称 ★★★
        if nav_elements:
            nav_names = [
                f"{r}({elements[r].get('name', '???')[:20]})"
                for r in nav_elements[:12]
            ]
            parts.append(f"导航栏项目: {', '.join(nav_names)}")
        top_nav_refs = regions.get("顶部导航区(y<150)", [])
        if top_nav_refs:
            top_nav_names = []
            for r in top_nav_refs:
                info = elements.get(r, {})
                role = info.get("role", "")
                name = info.get("name", "")
                if role in ("link", "nav_item", "button", "clickable_text",
                            "clickable_link", "tab", "menuitem") and name:
                    top_nav_names.append(f"{r}({name[:20]})")
            if top_nav_names:
                parts.append(f"顶部可点击项: {', '.join(top_nav_names[:15])}")

        # 检测有醒目背景的按钮（通常是 CTA 按钮）
        cta_buttons = [
            ref for ref, info in elements.items()
            if info.get("has_bg") and info.get("role") in ("button", "link")
        ]
        if cta_buttons:
            names = [f"{r}({elements[r].get('name', '')[:15]})" for r in cta_buttons[:4]]
            parts.append(f"醒目按钮: {', '.join(names)}")

        return " | ".join(parts) if parts else ""

    # ==================== ★ 新 Tab 下载等待器 ★ ====================

    async def _wait_for_new_tab_download(self, new_pages: list,
                                          timeout_seconds: float = 30,
                                          close_tabs: bool = True) -> List[Dict]:
        import time
        import aiohttp
        import aiofiles

        start = time.time()

        phase1_timeout = min(15, timeout_seconds)
        while time.time() - start < phase1_timeout:
            has_pending = self._has_pending_native_downloads()
            already_completed = self.consume_downloads()
            if already_completed:
                print(f"✅ [Phase1] 直接获取到已完成的下载")
                return already_completed

            if has_pending:
                print(f"✅ [Phase1] 检测到 Playwright download 事件，进入 save_as")
                break

            for i, p in enumerate(new_pages):
                if p and not p.is_closed():
                    try:
                        tab_url = p.url
                        elapsed = round(time.time() - start, 1)
                        if elapsed > 2 and int(elapsed * 2) % 4 == 0:
                            print(f"   ⏳ [Phase1] 新 Tab URL: {tab_url[:100]} (已等 {elapsed}s)")
                    except Exception:
                        pass

            all_closed = all(p.is_closed() for p in new_pages if p is not None)
            if all_closed:
                await asyncio.sleep(1.0)
                has_pending = self._has_pending_native_downloads()
                if has_pending:
                    break
                completed = self.consume_downloads()
                if completed:
                    return completed
                print(f"⚠️ [Phase1] 新 Tab 已关闭但没有 download 事件")
                break

            await asyncio.sleep(0.5)

        has_pending = self._has_pending_native_downloads()

        if has_pending:
            return await self._do_save_pending_downloads()

        open_tabs = [p for p in new_pages if p and not p.is_closed()]
        if not open_tabs:
            print(f"⚠️ [Phase2] 没有打开的新 Tab，无法兜底下载")
            return []

        new_tab = open_tabs[0]
        try:
            try:
                await new_tab.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass

            download_url = new_tab.url
            print(f"🔗 [Phase2] 新 Tab 最终 URL: {download_url}")

            is_download_url = self._looks_like_download_url(download_url)

            if not is_download_url:
                try:
                    page_text = await new_tab.locator("body").inner_text()
                    page_text = page_text[:500]
                    print(f"⚠️ [Phase2] 新 Tab 内容 (非下载页): {page_text[:200]}")
                except Exception:
                    pass
                # 移除了 await new_tab.close()，保留正常的页面让外层 act 方法去处理
                return []

            cookies = await self.context.cookies()
            cookie_header = "; ".join(
                f"{c['name']}={c['value']}" for c in cookies
            )
            print(f"🍪 [Phase2] 提取了 {len(cookies)} 个 cookies")

            filename = None
            from urllib.parse import urlparse
            parsed = urlparse(download_url)
            url_path = parsed.path
            path_parts = url_path.rstrip('/').split('/')
            if path_parts:
                last_part = path_parts[-1]
                if len(last_part) > 5 and not last_part.endswith('.html'):
                    filename = last_part
                    if not any(filename.lower().endswith(ext) for ext in ['.tar.gz', '.zip', '.tif', '.tiff', '.hdf', '.h5', '.hdf5', '.nc', '.grib', '.gpkg', '.geojson', '.json', '.kmz', '.kml', '.shp', '.7z', '.rar', '.gz']):
                        filename += '.tar.gz'

            if not filename:
                filename = f"download_{datetime.now().strftime('%H%M%S')}.tar.gz"

            save_dir = Path(self._download_dir_override or self.download_dir)
            save_dir.mkdir(parents=True, exist_ok=True)
            save_path = save_dir / filename

            print(f"📥 [Phase2] 开始 aiohttp 下载: {filename}")
            print(f"   URL: {download_url[:120]}")

            headers = {
                "Cookie": cookie_header,
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"
                ),
                "Referer": "https://www.gscloud.cn/",
            }

            connector = aiohttp.TCPConnector(ssl=False)
            timeout_obj = aiohttp.ClientTimeout(total=600, connect=30)
            async with aiohttp.ClientSession(
                connector=connector, timeout=timeout_obj
            ) as session:
                async with session.get(
                    download_url, headers=headers,
                    allow_redirects=True,
                    proxy=self._proxy_url,
                ) as resp:
                    print(f"   HTTP {resp.status} | Content-Type: {resp.headers.get('Content-Type', '?')}")
                    print(f"   Content-Length: {resp.headers.get('Content-Length', '?')}")
                    print(f"   Content-Disposition: {resp.headers.get('Content-Disposition', '无')}")

                    if resp.status != 200:
                        body = await resp.text()
                        print(f"   ❌ 非 200 响应: {body[:200]}")
                        if close_tabs:
                            try:
                                await new_tab.close()
                            except Exception:
                                pass
                        return [{
                            "filename": filename,
                            "status": "failed",
                            "error": f"HTTP {resp.status}",
                        }]

                    cd = resp.headers.get('Content-Disposition', '')
                    if 'filename=' in cd:
                        import re
                        match = re.search(r'filename[*]?=["\']?([^"\';\n]+)', cd)
                        if match:
                            real_name = match.group(1).strip()
                            if real_name:
                                filename = self._safe_filename(real_name)
                                save_path = save_dir / filename
                                print(f"   📝 从 Content-Disposition 获取文件名: {filename}")

                    total_size = int(resp.headers.get('Content-Length', 0))
                    downloaded = 0
                    last_report = time.time()

                    async with aiofiles.open(save_path, 'wb') as f:
                        async for chunk in resp.content.iter_chunked(65536):
                            await f.write(chunk)
                            downloaded += len(chunk)
                            now = time.time()
                            if now - last_report > 5:
                                mb = round(downloaded / (1024 * 1024), 1)
                                if total_size > 0:
                                    pct = round(downloaded / total_size * 100)
                                    print(f"   📊 {filename}: {mb} MB ({pct}%)")
                                else:
                                    print(f"   📊 {filename}: {mb} MB")
                                last_report = now

            size = save_path.stat().st_size if save_path.exists() else 0
            size_mb = round(size / (1024 * 1024), 2)
            print(f"✅ [Phase2] aiohttp 下载完成: {filename} ({size_mb} MB)")

            if self._on_download_complete_callback:
                try:
                    self._on_download_complete_callback(
                        filename, download_url, size, "")
                except Exception:
                    pass

            if close_tabs:
                try:
                    await new_tab.close()
                except Exception:
                    pass

            return [{
                "filename": filename,
                "url": download_url,
                "path": str(save_path),
                "size": size,
                "size_mb": size_mb,
                "status": "completed",
                "_method": "aiohttp_fallback",
            }]

        except Exception as e:
            print(f"❌ [Phase2] aiohttp 兜底下载失败: {e}")
            import traceback
            traceback.print_exc()
            if close_tabs:
                for p in open_tabs:
                    try:
                        if not p.is_closed():
                            await p.close()
                    except Exception:
                        pass
            return [{
                "filename": "unknown",
                "status": "failed",
                "error": str(e),
            }]

    async def _do_save_pending_downloads(self) -> List[Dict]:
        pending_with_obj = [
            (dl_id, info) for dl_id, info in self._pending_downloads.items()
            if info.get("_download_obj") is not None and info.get("status") == "downloading"
        ]

        if not pending_with_obj:
            return self.consume_downloads()

        collected = []
        for dl_id, info in pending_with_obj:
            dl_obj = info["_download_obj"]
            save_path = Path(info["path"])
            filename = info.get("filename", "?")

            try:
                filename = self._safe_filename(dl_obj.suggested_filename or filename)
                save_path = save_path.parent / filename
                info["filename"] = filename
                info["path"] = str(save_path)
            except Exception:
                pass

            print(f"💾 [Playwright 下载] {filename}")
            print(f"   URL: {info.get('url', '?')[:120]}")
            print(f"   目标: {save_path}")
            print(f"   ⏳ save_as 进行中 (大文件需要数分钟, 期间控制台无进度)...")

            try:
                save_path.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.wait_for(
                    dl_obj.save_as(str(save_path)),
                    timeout=600,
                )
                size = save_path.stat().st_size if save_path.exists() else 0
                size_mb = round(size / (1024 * 1024), 2)
                info.update({"status": "completed", "size": size, "size_mb": size_mb})
                if "_download_obj" in info:
                    del info["_download_obj"]

                print(f"✅ [下载完成] {filename} ({size_mb} MB)")

                if self._on_download_complete_callback:
                    try:
                        self._on_download_complete_callback(
                            filename, info.get("url", ""), size, "")
                    except Exception:
                        pass

                collected.append({
                    "filename": filename,
                    "url": info.get("url", ""),
                    "path": str(save_path),
                    "size": size,
                    "size_mb": size_mb,
                    "status": "completed",
                })

            except asyncio.TimeoutError:
                print(f"⏳ [下载超时] {filename} 超过 600s")
                if save_path.exists():
                    partial = round(save_path.stat().st_size / (1024*1024), 2)
                    print(f"   部分下载: {partial} MB")
                collected.append({
                    "filename": filename, "status": "timeout",
                    "message": "下载超时, 文件可能过大",
                })
                if "_download_obj" in info:
                    del info["_download_obj"]

            except Exception as e:
                err = str(e)
                print(f"❌ [下载失败] {filename}: {err}")
                info.update({"status": "failed", "error": err})
                if "_download_obj" in info:
                    del info["_download_obj"]
                collected.append({
                    "filename": filename, "status": "failed", "error": err,
                })

        return collected

    # ==================== Act — 统一交互 ====================

    async def act(self, ref: str, action_type: str, text: str = "",
                  key: str = "", to_ref: str = "", option: str = "",
                  timeout: int = 10000) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}

        if ref not in self._ref_map:
            return {
                "success": False,
                "error": f"Ref '{ref}' 不存在或已过期。请重新调用 snapshot！",
            }

        ref_info = self._ref_map[ref]
        if ref_info["snapshot_id"] != self._ref_snapshot_id:
            return {
                "success": False,
                "error": (
                    f"Ref '{ref}' 已过期 (当前版本 #{self._ref_snapshot_id})。"
                    "请重新 snapshot。"
                ),
            }

        try:
            locator = self._resolve_ref_locator(page, ref_info)

            # ★ v4.4 修复: 点击时自动寻找最近的 <a href>，确保导航生效
            # 场景1: 容器 <div> 包裹 <a href> → 检查子元素
            # 场景2: <a href> 包裹 <h3> → 检查父元素 (TPDC 搜索结果)
            #
            # ★★★ 关键安全限制: 仅当元素本身不是可交互标签时才升级 ★★★
            # input/button/select/textarea/a 这些标签本身就应该被直接点击
            # 不应该向上查找父级 <a href>，否则会"劫持"到附近的外部链接
            if action_type in ("click", "dblclick"):
                try:
                    elem_role = ref_info.get("role", "")
                    elem_name = ref_info.get("name", "").lower()
                    # ★ 仅对非原生可交互元素执行链接升级
                    is_native_interactive = elem_role in (
                        "input_text", "input_password", "input_email", "input_search",
                        "input_number", "input_tel", "input_url", "input_file",
                        "input_checkbox", "input_radio", "input_submit", "input_button",
                        "button", "dropdown", "textarea", "checkbox", "radio",
                        "combobox", "switch", "slider",
                    )
                    # ★★★ v7.2 Fix-A: 图标按钮 / 操作类元素不做链接升级 ★★★
                    is_action_icon = elem_role in (
                        "clickable_icon", "image", "clickable_text", "clickable_link",
                        "clickable_cell", "clickable",
                    ) and any(kw in elem_name for kw in [
                        '下载', 'download', '查看', 'view', '编辑', 'edit',
                        '删除', 'delete', '复制', 'copy', '刷新', 'refresh',
                        '展开', 'expand', '收起', 'collapse', '关闭', 'close',
                        '保存', 'save', '上传', 'upload', '分享', 'share',
                        '外链', '链接', 'link', '箭头', 'arrow', '搜索', 'search',
                        '收藏', 'favorite', '设置', 'setting', '打印', 'print',
                        '播放', 'play', '暂停', 'pause', '新增', 'add', 'plus',
                        '文件', 'file', '筛选', 'filter', '排序', 'sort',
                    ])
                    if not is_native_interactive and not is_action_icon:
                        # 先查子元素
                        inner_links = locator.locator("a[href]")
                        if await inner_links.count() > 0:
                            locator = inner_links.first
                        else:
                            # 再查父元素: 用 JS closest() 向上找 <a href>
                            ref_geo_id = ref_info.get("_geo_id")
                            if ref_geo_id is not None:
                                tagged = await page.evaluate(f"""(() => {{
                                    const el = document.querySelector('[geo-id="{ref_geo_id}"]');
                                    const a = el && el.closest('a[href]');
                                    if (a && !a.getAttribute('href').startsWith('javascript:')) {{
                                        a.setAttribute('geo-parent-link', '{ref_geo_id}');
                                        return true;
                                    }}
                                    return false;
                                }})()""")
                                if tagged:
                                    locator = page.locator(f"[geo-parent-link='{ref_geo_id}']").first
                except Exception:
                    pass

            pre_url = page.url
            pre_state = await self._capture_page_state(page)
            verification: Dict[str, Any] = {}

            async def _read_control_value(control) -> str:
                try:
                    return await control.input_value(timeout=min(timeout, 3000))
                except Exception:
                    return await control.evaluate(
                        "(el) => String(el.value ?? el.textContent ?? '')"
                    )

            async def _finalize_action_result(result: Dict[str, Any]) -> Dict[str, Any]:
                active_page = self.page
                if not active_page or active_page.is_closed():
                    active_page = page
                post_state = await self._capture_page_state(active_page)
                state_changed = pre_state["signature"] != post_state["signature"]

                result["state_signature"] = post_state["signature"]
                result["previous_state_signature"] = pre_state["signature"]
                result["state_changed"] = state_changed
                result["element_name"] = str(ref_info.get("name", ""))[:160]
                if ref_info.get("href"):
                    result["element_href"] = str(ref_info["href"])[:500]

                result.update(verification)
                from_domain = (urlparse(pre_url).hostname or "").lower()
                to_domain = (urlparse(post_state["url"]).hostname or "").lower()
                if from_domain and to_domain and from_domain != to_domain:
                    result["cross_domain_navigation"] = True
                    result["from_domain"] = from_domain
                    result["to_domain"] = to_domain
                    result["external_link"] = (
                        "外链" in result["element_name"]
                        or "external" in result["element_name"].lower()
                    )

                diagnostics = result.setdefault("diagnostics", [])
                if verification.get("value_verified") is False:
                    diagnostics.append({
                        "code": "VALUE_MISMATCH",
                        "message": "The control value does not match the requested value.",
                        "recoverable": True,
                    })
                if (
                    "未检测到下载启动" in str(result.get("message", ""))
                    or "download did not start" in str(result.get("message", "")).lower()
                ):
                    diagnostics.append({
                        "code": "DOWNLOAD_NOT_TRIGGERED",
                        "message": (
                            "A download-like page opened, but no browser download "
                            "event was captured."
                        ),
                        "recoverable": True,
                    })

                meaningful_change = any([
                    result.get("downloads"),
                    result.get("navigated"),
                    result.get("url_changed"),
                    result.get("_new_tab_content"),
                    state_changed,
                    verification.get("value_verified") is True,
                ])
                monitored_actions = {
                    "click", "dblclick", "fill", "type", "press",
                    "check", "uncheck", "select", "drag",
                }
                if action_type in monitored_actions and not meaningful_change:
                    diagnostics.append({
                        "code": "NO_STATE_CHANGE",
                        "message": (
                            "The action completed without a detectable URL, DOM, "
                            "download, tab, or control-value change."
                        ),
                        "recoverable": True,
                    })
                if not diagnostics:
                    result.pop("diagnostics", None)
                return result

            self._new_pages_since_last_action.clear()

            # ★★★ v7.2 Fix-B: Vue SPA geo-id 失效坐标回退 ★★★
            async def _click_with_fallback(loc, ref_inf, act_type, tout):
                """先尝试 locator 点击，失败后用坐标兜底"""
                try:
                    if act_type == "click":
                        await loc.click(timeout=tout)
                    else:
                        await loc.dblclick(timeout=tout)
                    return True
                except Exception as e:
                    err_str = str(e)
                    if not any(kw in err_str.lower() for kw in [
                        "timeout", "waiting for locator", "not found",
                        "no element", "strict mode", "resolved to",
                    ]):
                        raise
                    box = ref_inf.get("_box")
                    if not box:
                        raise
                    bx, by, bw, bh = box
                    cx, cy = bx + bw // 2, by + bh // 2
                    print(f"  🔄 [Fix-B] geo-id 定位失败，坐标回退点击: ({cx}, {cy})")
                    vp = page.viewport_size or {"height": 1080}
                    if cy < 0 or cy > vp["height"]:
                        await page.mouse.wheel(0, cy - vp["height"] // 2)
                        await page.wait_for_timeout(300)
                    await page.mouse.click(cx, cy)
                    return True

            if action_type in ("click", "dblclick"):
                await _click_with_fallback(locator, ref_info, action_type, timeout)
            elif action_type == "fill":
                await locator.fill(text, timeout=timeout)
                actual_value = await _read_control_value(locator)
                verification.update({
                    "expected_value": text,
                    "actual_value": actual_value,
                    "value_verified": actual_value == text,
                })
            elif action_type == "type":
                await locator.press_sequentially(text, delay=50, timeout=timeout)
                actual_value = await _read_control_value(locator)
                verification.update({
                    "expected_value": text,
                    "actual_value": actual_value,
                    "value_verified": actual_value.endswith(text),
                })
            elif action_type == "press":
                await locator.press(key or text or "Enter", timeout=timeout)
            elif action_type == "hover":
                try:
                    await locator.hover(timeout=timeout)
                except Exception as e:
                    box = ref_info.get("_box")
                    if box and any(kw in str(e).lower() for kw in ["timeout", "waiting for locator"]):
                        bx, by, bw, bh = box
                        cx, cy = bx + bw // 2, by + bh // 2
                        print(f"  🔄 [Fix-B] hover 坐标回退: ({cx}, {cy})")
                        await page.mouse.move(cx, cy)
                    else:
                        raise
            elif action_type == "check":
                await locator.check(timeout=timeout)
                actual_checked = await locator.is_checked(timeout=min(timeout, 3000))
                verification.update({
                    "expected_value": True,
                    "actual_value": actual_checked,
                    "value_verified": actual_checked is True,
                })
            elif action_type == "uncheck":
                await locator.uncheck(timeout=timeout)
                actual_checked = await locator.is_checked(timeout=min(timeout, 3000))
                verification.update({
                    "expected_value": False,
                    "actual_value": actual_checked,
                    "value_verified": actual_checked is False,
                })
            elif action_type == "select":
                selected_values = await locator.select_option(
                    option or text, timeout=timeout
                )
                verification.update({
                    "expected_value": option or text,
                    "actual_value": selected_values,
                    "value_verified": isinstance(selected_values, list) and len(selected_values) > 0,
                })
            elif action_type == "scroll_into_view":
                await locator.scroll_into_view_if_needed(timeout=timeout)
            elif action_type == "focus":
                await locator.focus(timeout=timeout)
            elif action_type == "drag":
                if to_ref not in self._ref_map:
                    return {"success": False, "error": f"拖拽目标 ref '{to_ref}' 无效"}
                to_locator = self._resolve_ref_locator(page, self._ref_map[to_ref])
                await locator.drag_to(to_locator, timeout=timeout)
            else:
                return {"success": False, "error": f"未知操作: {action_type}"}

            dom_changing_actions = {"click", "dblclick", "select", "drag"}
            if action_type in dom_changing_actions:
                self._invalidate_refs()

            if action_type in ("click", "dblclick"):
                await page.wait_for_timeout(500)
                post_url = page.url
                url_changed = post_url != pre_url

                if not url_changed:
                    new_pages = list(self._new_pages_since_last_action)

                    if not new_pages:
                        for _poll in range(5):
                            await page.wait_for_timeout(500)
                            new_pages = list(self._new_pages_since_last_action)
                            if new_pages:
                                break
                            direct_downloads = await self._collect_any_downloads(timeout_seconds=30)
                            if direct_downloads:
                                self._new_pages_since_last_action.clear()
                                result = {
                                    "success": True, "action": action_type,
                                    "ref": ref, "url": page.url,
                                    "title": await page.title(),
                                    "navigated": False, "url_changed": False,
                                    "downloads": direct_downloads,
                                    "_method": "direct_download_poll",
                                    "message": f"Download completed: {len(direct_downloads)} file(s).",
                                }
                                self._attach_dialog(result)
                                return await _finalize_action_result(result)

                    self._new_pages_since_last_action.clear()

                    if new_pages:
                        print(f"🔗 [act] 点击后检测到 {len(new_pages)} 个新 Tab，等待下载...")
                        downloads = await self._wait_for_new_tab_download(
                            new_pages, timeout_seconds=30
                        )
                        if downloads:
                            for p in new_pages:
                                if p and not p.is_closed():
                                    try:
                                        await p.close()
                                    except Exception:
                                        pass
                            closed_tids = [
                                tid for tid, pg in self._pages.items()
                                if pg.is_closed()
                            ]
                            for tid in closed_tids:
                                del self._pages[tid]
                            if self._active_tab_id in closed_tids:
                                self._active_tab_id = None
                                for tid, pg in self._pages.items():
                                    if not pg.is_closed():
                                        self._active_tab_id = tid
                                        break

                            bg_count = sum(
                                1 for d in downloads if d.get("_background")
                            )
                            if bg_count > 0:
                                msg = (
                                    f"✅ 检测到 {len(downloads)} 个文件正在后台下载！"
                                    f"文件保存在任务目录，下载完成后会自动记录。"
                                    f"请直接向用户汇报下载已启动，不需要额外操作。"
                                )
                            else:
                                msg = f"✅ {len(downloads)} 个文件下载完成"

                            result = {
                                "success": True, "action": action_type,
                                "ref": ref, "url": page.url,
                                "title": await page.title(),
                                "navigated": False, "url_changed": False,
                                "downloads": downloads,
                                "_new_tab_download": True,
                                "message": msg,
                            }
                            self._attach_dialog(result)
                            return await _finalize_action_result(result)

                        open_new_tabs = [
                            p for p in new_pages if not p.is_closed()
                        ]
                        if open_new_tabs:
                            new_tab = open_new_tabs[0]
                            new_url = new_tab.url

                            is_download_page = self._looks_like_download_url(new_url)

                            if is_download_page or new_url in ("", "about:blank"):
                                print(f"⚠️ [act] 新 Tab 可能是下载页面: {new_url[:80]}")
                                await asyncio.sleep(0.5)
                                final_downloads = await self._collect_any_downloads(timeout_seconds=30)

                                for p in open_new_tabs:
                                    try:
                                        await p.close()
                                    except Exception:
                                        pass

                                if final_downloads:
                                    result = {
                                        "success": True, "action": action_type,
                                        "ref": ref, "url": page.url,
                                        "title": await page.title(),
                                        "navigated": False, "url_changed": False,
                                        "downloads": final_downloads,
                                        "_new_tab_download": True,
                                        "message": (
                                            "✅ 文件正在后台下载中，保存在任务目录。"
                                            "请直接汇报下载已启动。"
                                        ),
                                    }
                                    self._attach_dialog(result)
                                    return await _finalize_action_result(result)
                                else:
                                    result = {
                                        "success": True, "action": action_type,
                                        "ref": ref, "url": page.url,
                                        "title": await page.title(),
                                        "navigated": False, "url_changed": False,
                                        "message": (
                                            f"点击后打开了下载页面 ({new_url[:60]})，"
                                            "但未检测到下载启动。可能需要登录或权限不足。"
                                        ),
                                    }
                                    self._attach_dialog(result)
                                    return await _finalize_action_result(result)
                            else:
                                for tid, pg in self._pages.items():
                                    if pg is new_tab and not pg.is_closed():
                                        self._active_tab_id = tid
                                        break
                                result = {
                                    "success": True, "action": action_type,
                                    "ref": ref, "url": new_tab.url,
                                    "title": await new_tab.title(),
                                    "navigated": True, "url_changed": True,
                                    "_new_tab_content": True,
                                    "message": "点击后打开了新标签页",
                                }
                                self._attach_dialog(result)
                                return await _finalize_action_result(result)
                else:
                    self._new_pages_since_last_action.clear()

                pre_parsed = urlparse(pre_url)
                post_parsed = urlparse(post_url)
                real_navigation = (
                    pre_parsed.netloc != post_parsed.netloc
                    or pre_parsed.path != post_parsed.path
                )

                if real_navigation:
                    await self._wait_for_redirect_settle(page)

                result = {
                    "success": True, "action": action_type, "ref": ref,
                    "url": page.url, "title": await page.title(),
                    "navigated": real_navigation, "url_changed": url_changed,
                }
                if url_changed:
                    result["previous_url"] = pre_url

                if real_navigation:
                    popup_info = await self._auto_dismiss_dom_popups(page)
                    if popup_info:
                        result["popup_dismissed"] = popup_info

                downloads = await self._collect_any_downloads(timeout_seconds=30)
                if not downloads and real_navigation and self._looks_like_download_url(page.url):
                    downloads = await self._wait_for_new_tab_download(
                        [page], timeout_seconds=30, close_tabs=False
                    )
                if downloads:
                    result["downloads"] = downloads
                    result["message"] = f"Download completed: {len(downloads)} file(s)."

                self._attach_dialog(result)
                return await _finalize_action_result(result)

            await page.wait_for_timeout(500)
            post_url = page.url

            pre_parsed = urlparse(pre_url)
            post_parsed = urlparse(post_url)
            real_navigation = (
                pre_parsed.netloc != post_parsed.netloc
                or pre_parsed.path != post_parsed.path
            )
            url_changed = post_url != pre_url

            if real_navigation:
                await self._wait_for_redirect_settle(page)

            result = {
                "success": True, "action": action_type, "ref": ref,
                "url": page.url, "title": await page.title(),
                "navigated": real_navigation, "url_changed": url_changed,
            }
            if url_changed:
                result["previous_url"] = pre_url

            if real_navigation:
                popup_info = await self._auto_dismiss_dom_popups(page)
                if popup_info:
                    result["popup_dismissed"] = popup_info

            downloads = await self._collect_any_downloads(timeout_seconds=30)
            if not downloads and real_navigation and self._looks_like_download_url(page.url):
                downloads = await self._wait_for_new_tab_download(
                    [page], timeout_seconds=30, close_tabs=False
                )
            if downloads:
                result["downloads"] = downloads
                result["message"] = f"Download completed: {len(downloads)} file(s)."

            self._attach_dialog(result)
            return await _finalize_action_result(result)

        except Exception as e:
            err = str(e)
            self._invalidate_refs()
            if "Timeout" in err or "timeout" in err:
                try:
                    if page.url != pre_url:
                        await self._wait_for_redirect_settle(page)
                        return {
                            "success": True, "action": action_type, "ref": ref,
                            "url": page.url, "navigated": True,
                            "_timeout_but_navigated": True,
                        }
                except Exception:
                    pass
            return {"success": False, "error": f"操作失败: {err}"}

    def _resolve_ref_locator(self, page, ref_info):
        if ref_info.get("_source") == "dom_scan":
            geo_id = ref_info.get("_geo_id")
            if geo_id is not None:
                return page.locator(f"[geo-id='{geo_id}']").first
            if ref_info.get("_css_selector"):
                return page.locator(ref_info["_css_selector"]).first

        role = ref_info.get("role")
        name = ref_info.get("name")
        pw_role = {
            "link": "link", "button": "button",
            "textbox": "textbox", "checkbox": "checkbox",
            "radio": "radio", "tab": "tab", "menuitem": "menuitem",
        }.get(role)

        if pw_role and name:
            return page.get_by_role(pw_role, name=name).first
        elif pw_role:
            return page.get_by_role(pw_role).first
        elif name:
            return page.get_by_text(name, exact=False).first
        else:
            return page.locator(f"[role='{role}']").first

    def _invalidate_refs(self):
        self._ref_snapshot_id += 1

    # ==================== 其他工具 ====================

    async def screenshot(self, filename: Optional[str] = None,
                         full_page: bool = False,
                         ref: Optional[str] = None) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        try:
            if not filename:
                filename = f"screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            save_dir = self.download_dir / "screenshot"
            save_dir.mkdir(parents=True, exist_ok=True)
            save_path = str(save_dir / filename)
            if ref and ref in self._ref_map:
                locator = self._resolve_ref_locator(page, self._ref_map[ref])
                await locator.screenshot(path=save_path)
            else:
                await page.screenshot(path=save_path, full_page=full_page)
            return {"success": True, "path": save_path, "filename": filename}
        except Exception as e:
            return {"success": False, "error": f"截图失败: {str(e)}"}

    async def evaluate(self, expression: str, wait_after: int = 0) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        try:
            result = await page.evaluate(expression)
            if wait_after > 0:
                await page.wait_for_timeout(wait_after)
            return {"success": True, "result": str(result) if result is not None else None}
        except Exception as e:
            return {"success": False, "error": f"JS 执行失败: {str(e)}"}

    async def scroll(self, direction: str = "down", pixels: int = 500,
                     ref: Optional[str] = None) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        try:
            if ref and ref in self._ref_map:
                locator = self._resolve_ref_locator(page, self._ref_map[ref])
                await locator.scroll_into_view_if_needed()
                await page.wait_for_timeout(300)
            else:
                scroll_map = {
                    "down": f"window.scrollBy(0, {pixels})",
                    "up": f"window.scrollBy(0, {-pixels})",
                    "top": "window.scrollTo(0, 0)",
                    "bottom": "window.scrollTo(0, document.body.scrollHeight)",
                }
                js = scroll_map.get(direction, scroll_map["down"])
                await page.evaluate(js)
                await page.wait_for_timeout(300)
            pos = await page.evaluate(
                """() => ({
                    scrollY: Math.round(window.scrollY),
                    pageHeight: document.body.scrollHeight,
                    percent: Math.round(
                        window.scrollY
                        / Math.max(1, document.body.scrollHeight - window.innerHeight)
                        * 100
                    )
                })"""
            )
            self._invalidate_refs()
            return {"success": True, "direction": direction, **pos}
        except Exception as e:
            return {"success": False, "error": f"滚动失败: {str(e)}"}

    async def wait(self, selector: Optional[str] = None, text: Optional[str] = None,
                   url_pattern: Optional[str] = None, load_state: Optional[str] = None,
                   js_fn: Optional[str] = None, timeout: int = 30000) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        results = {}
        try:
            tasks = []
            if selector:
                tasks.append(("selector", page.wait_for_selector(selector, state="visible", timeout=timeout)))
            if text:
                tasks.append(("text", page.get_by_text(text).first.wait_for(state="visible", timeout=timeout)))
            if url_pattern:
                tasks.append(("url", page.wait_for_url(url_pattern, timeout=timeout)))
            if load_state:
                tasks.append(("load", page.wait_for_load_state(load_state, timeout=timeout)))
            if js_fn:
                tasks.append(("js", page.wait_for_function(js_fn, timeout=timeout)))
            if not tasks:
                return {"success": False, "error": "至少需要一个等待条件"}
            for name, task in tasks:
                try:
                    await task
                    results[name] = "ok"
                except Exception as e:
                    results[name] = f"failed: {str(e)[:80]}"
            all_ok = all(v == "ok" for v in results.values())
            return {"success": all_ok, "results": results, "url": page.url}
        except Exception as e:
            return {"success": False, "error": f"等待失败: {str(e)}"}

    async def get_content(self, selector: Optional[str] = None,
                          content_type: str = "text") -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        try:
            if selector:
                loc = page.locator(selector)
                if content_type == "html":
                    content = await loc.first.inner_html()
                else:
                    content = await loc.first.inner_text()
            else:
                if content_type == "html":
                    content = await page.content()
                else:
                    content = await page.locator("body").inner_text()
            if len(content) > 15000:
                content = content[:15000] + "\n... (已截断)"
            return {"success": True, "url": page.url, "content": content, "length": len(content)}
        except Exception as e:
            return {"success": False, "error": f"获取内容失败: {str(e)}"}

    async def arm_dialog(self, action: str = "accept", text: str = "") -> Dict[str, Any]:
        self._armed_dialog = {"action": action, "text": text}
        return {"success": True, "message": f"Dialog handler armed: {action}"}

    async def upload(self, ref: str, files: List[str]) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        if ref not in self._ref_map:
            return {"success": False, "error": f"Ref '{ref}' 不存在"}
        try:
            locator = self._resolve_ref_locator(page, self._ref_map[ref])
            await locator.set_input_files(files)
            self._invalidate_refs()
            return {"success": True, "files": files, "ref": ref}
        except Exception as e:
            return {"success": False, "error": f"上传失败: {str(e)}"}

    async def click_and_download(self, ref: str, save_dir: Optional[str] = None,
                                 timeout: int = 60000) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        if ref not in self._ref_map:
            return {"success": False, "error": f"Ref '{ref}' 不存在"}

        dest_dir = Path(save_dir) if save_dir else self.download_dir
        dest_dir.mkdir(parents=True, exist_ok=True)
        self.set_download_dir(str(dest_dir))
        locator = self._resolve_ref_locator(page, self._ref_map[ref])

        try:
            self.consume_downloads()
            self._new_pages_since_last_action.clear()
            pre_url = page.url

            await locator.click(timeout=min(timeout, 10000))
            self._invalidate_refs()
            await page.wait_for_timeout(500)

            has_pending = self._has_pending_native_downloads()
            direct_completed = self.consume_downloads()
            if direct_completed:
                dl = direct_completed[0]
                return {"success": True, "filename": dl.get("filename"), "path": dl.get("path"),
                        "size": dl.get("size"), "size_mb": dl.get("size_mb"),
                        "download_url": dl.get("url"), "_method": "direct_download"}

            if has_pending:
                downloads = await self._wait_for_new_tab_download([], timeout_seconds=timeout / 1000.0)
                if downloads:
                    dl = downloads[0]
                    if dl.get("status") == "failed":
                        return {"success": False, "error": f"下载失败: {dl.get('error')}"}
                    return {"success": True, "filename": dl.get("filename"), "path": dl.get("path"),
                            "size": dl.get("size"), "size_mb": dl.get("size_mb"),
                            "download_url": dl.get("url"), "_method": "direct_pending"}

            new_pages = list(self._new_pages_since_last_action)
            if not new_pages:
                for _ in range(6):
                    await page.wait_for_timeout(500)
                    new_pages = list(self._new_pages_since_last_action)
                    if new_pages:
                        break
                    has_pending = self._has_pending_native_downloads()
                    if has_pending:
                        break

            self._new_pages_since_last_action.clear()

            if new_pages or has_pending:
                print(f"🔗 [click_download] 检测到 {len(new_pages)} 个新 Tab，等待下载...")
                downloads = await self._wait_for_new_tab_download(new_pages, timeout_seconds=timeout / 1000.0)
                for p in new_pages:
                    if p and not p.is_closed():
                        try:
                            await p.close()
                        except Exception:
                            pass
                if downloads:
                    dl = downloads[0]
                    if dl.get("status") == "failed":
                        return {"success": False, "error": f"下载失败: {dl.get('error')}"}
                    return {"success": True, "filename": dl.get("filename"), "path": dl.get("path"),
                            "size": dl.get("size"), "size_mb": dl.get("size_mb"),
                            "download_url": dl.get("url"), "_method": "new_tab_download"}

            import time
            start_time = time.time()
            timeout_s = timeout / 1000.0
            while time.time() - start_time < timeout_s:
                downloads = self.consume_downloads()
                if downloads:
                    dl = downloads[0]
                    if dl.get("status") == "failed":
                        return {"success": False, "error": f"下载失败: {dl.get('error')}"}
                    return {"success": True, "filename": dl.get("filename"), "path": dl.get("path"),
                            "size": dl.get("size"), "size_mb": dl.get("size_mb"),
                            "download_url": dl.get("url"), "_method": "polling"}
                has_pending = self._has_pending_native_downloads()
                if has_pending:
                    saved = await self._wait_for_new_tab_download([], timeout_seconds=timeout_s - (time.time() - start_time))
                    if saved:
                        dl = saved[0]
                        if dl.get("status") == "failed":
                            return {"success": False, "error": f"下载失败: {dl.get('error')}"}
                        return {"success": True, "filename": dl.get("filename"), "path": dl.get("path"),
                                "size": dl.get("size"), "size_mb": dl.get("size_mb"),
                                "download_url": dl.get("url"), "_method": "polling_save"}
                await asyncio.sleep(0.5)

            return {"success": False, "timeout": True, "error": f"等待下载超时 ({timeout/1000}秒)。"}

        except Exception as e:
            self._invalidate_refs()
            return {"success": False, "error": f"点击下载操作异常: {str(e)}"}

    async def pdf(self, filename: Optional[str] = None) -> Dict[str, Any]:
        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动 Tab"}
        try:
            if not filename:
                filename = f"page_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"
            save_dir = self.download_dir / "pdf"
            save_dir.mkdir(parents=True, exist_ok=True)
            save_path = str(save_dir / filename)
            await page.pdf(path=save_path)
            return {"success": True, "path": save_path, "filename": filename}
        except Exception as e:
            return {"success": False, "error": f"PDF 导出失败: {str(e)}"}

    async def _wait_for_redirect_settle(self, page, timeout_ms: int = 15000):
        import time
        deadline = time.monotonic() + timeout_ms / 1000
        last_url = page.url
        while time.monotonic() < deadline:
            await page.wait_for_timeout(600)
            if page.is_closed():
                return
            if page.url == last_url:
                return
            last_url = page.url

    async def _auto_dismiss_dom_popups(self, page) -> Optional[Dict]:
        try:
            await page.wait_for_timeout(1500)
            result = await page.evaluate(r"""() => {
                let dismissed = 0;
                const closeKw = [
                    'close','dismiss','accept','agree','got it','ok','skip',
                    'skip for now','no thanks','not now','later','continue',
                    'cancel','hide','done','关闭','知道了','同意','跳过','确定'
                ];
                const dialogs = document.querySelectorAll(
                    '[role="dialog"], [role="alertdialog"], [aria-modal="true"]'
                );
                dialogs.forEach(d => {
                    const s = window.getComputedStyle(d);
                    if (s.display === 'none' || s.visibility === 'hidden') return;
                    const btns = d.querySelectorAll('button, a, [role="button"]');
                    btns.forEach(b => {
                        const t = (b.innerText || '').trim().toLowerCase();
                        const cls = (typeof b.className === 'string' ? b.className : '').toLowerCase();
                        const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                        if (closeKw.some(kw => t.includes(kw) || cls.includes(kw) || aria.includes(kw))
                            || t === '×' || t === 'x') {
                            b.click(); dismissed++;
                        }
                    });
                });
                const joyride = document.querySelectorAll(
                    '.react-joyride__overlay, [data-test-id*="joyride"], '
                    + '.react-joyride__tooltip, .__floater, [class*="joyride"], '
                    + '[class*="tour-overlay"], [class*="onboarding"]'
                );
                joyride.forEach(el => { el.remove(); dismissed++; });
                document.querySelectorAll(
                    '[data-action="skip"], [data-action="close"], [aria-label="Skip"]'
                ).forEach(b => { try { b.click(); dismissed++; } catch(e) {} });
                const cookieBanners = document.querySelectorAll(
                    '[class*="cookie"], [class*="consent"], [class*="gdpr"], '
                    + '[id*="cookie"], [id*="consent"], [class*="banner"]'
                );
                cookieBanners.forEach(el => {
                    const s = window.getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return;
                    const rect = el.getBoundingClientRect();
                    if ((s.position === 'fixed' || s.position === 'sticky') && rect.height > 30) {
                        const btns = el.querySelectorAll('button, a, [role="button"]');
                        btns.forEach(b => {
                            const t = (b.innerText || '').trim().toLowerCase();
                            if (closeKw.some(kw => t.includes(kw))) { b.click(); dismissed++; }
                        });
                    }
                });
                document.querySelectorAll('div, section').forEach(el => {
                    const s = window.getComputedStyle(el);
                    if (s.position !== 'fixed') return;
                    const z = parseInt(s.zIndex);
                    if (isNaN(z) || z < 999) return;
                    const rect = el.getBoundingClientRect();
                    if (rect.width < window.innerWidth * 0.8 || rect.height < window.innerHeight * 0.8) return;
                    const cls = ((typeof el.className === 'string' ? el.className : '') + ' ' + (el.id || '')).toLowerCase();
                    if (/overlay|mask|backdrop|modal-backdrop|joyride/.test(cls)) {
                        el.style.display = 'none'; dismissed++;
                    }
                });
                if (document.body.style.overflow === 'hidden') { document.body.style.overflow = ''; dismissed++; }
                if (document.documentElement.style.overflow === 'hidden') { document.documentElement.style.overflow = ''; dismissed++; }
                document.body.classList.remove('modal-open', 'no-scroll', 'overflow-hidden');
                return dismissed;
            }""")
            if result and result > 0:
                return {"dismissed": result, "message": f"自动关闭 {result} 个弹窗/遮罩"}
        except Exception:
            pass
        return None

    def _attach_dialog(self, result: dict):
        if self.last_dialog:
            result["dialog"] = self.last_dialog
            self.last_dialog = None

    # ==================== 滑块拼图验证码处理 (Jigsaw Puzzle CAPTCHA) ====================

    async def slide_captcha(
        self,
        slider_selector: str = None,
        slider_ref: str = None,
        bg_selector: str = None,
        piece_selector: str = None,
        drag_distance: int = None,
        max_retries: int = 3,
        timeout: int = 15000,
    ) -> Dict[str, Any]:
        """
        处理滑块拼图验证码 (Jigsaw Puzzle CAPTCHA)。

        ★ 专门针对拼图类型: 背景图上有一个拼图形缺口，用户需要将拼图块水平拖动到缺口位置使其重合。

        完整流程：
          1. 定位验证码区域，找到拖拽按钮（handle）坐标
          2. 定位背景图(bg)和拼图块(piece)两个 canvas/img 元素
          3. 分别截图 bg 和 piece，用多种方法识别缺口 x 坐标:
             a) ddddocr slide_match（优先）
             b) OpenCV 模板匹配（降级）
             c) OpenCV Canny 边缘检测（兜底）
          4. 获取拼图块当前 x 位置，计算精确拖拽距离 = 缺口x - 拼图块当前x
          5. 从 slider_tracks.json 随机选一条真实人类轨迹，等比拉伸后执行拖拽
          6. 判断是否通过（成功文字 / 区域特征消失 / 页面跳转）
        """
        import asyncio, random, os, json as _json

        await self.ensure_browser()
        page = self.page
        if not page:
            return {"success": False, "error": "无活动标签页"}

        # ── 获取验证码整体区域坐标 ────────────────────────────────────
        captcha_bounds = None
        if slider_ref and slider_ref in self._ref_map:
            stored = self._ref_map[slider_ref].get("_box")
            if stored and len(stored) == 4:
                x, y, w, h = stored
                captcha_bounds = {"x": x, "y": y, "width": w, "height": h}
                print(f"  📌 [PuzzleCaptcha] 验证码区域 ref={slider_ref}: {captcha_bounds}")

        # 如果没有通过 ref 拿到 bounds，尝试自动扫描验证码容器
        if not captcha_bounds:
            captcha_bounds = await self._auto_detect_captcha_bounds(page)
            if captcha_bounds:
                print(f"  📌 [PuzzleCaptcha] 自动检测到验证码区域: {captcha_bounds}")

        # ── 找拖拽按钮坐标 ────────────────────────────────────────────
        handle_pos = None
        if captcha_bounds:
            handle_pos = await self._find_handle_in_captcha(page, captcha_bounds)
            print(f"  🎯 [PuzzleCaptcha] 拖拽按钮坐标: {handle_pos}")

        # 没有 captcha_bounds 时 fallback 到 CSS 选择器
        handle_locator = None
        resolved_sel = slider_selector
        if handle_pos is None:
            if not resolved_sel:
                resolved_sel = await self._auto_detect_slider_selector(page)
            if not resolved_sel:
                resolved_sel = await self._js_scan_slider(page)
            if not resolved_sel:
                return {"success": False, "error": "未找到滑块按钮，请传入 slider_ref"}
            handle_locator = page.locator(resolved_sel).first

        # ── 加载人类轨迹库 ────────────────────────────────────────────
        tracks = self._load_slider_tracks()

        for attempt in range(1, max_retries + 1):
            print(f"  🔄 [PuzzleCaptcha] 第 {attempt}/{max_retries} 次尝试")
            try:
                # 获取拖拽起点
                if handle_pos:
                    hx, hy = handle_pos["cx"], handle_pos["cy"]
                else:
                    box = await handle_locator.bounding_box(timeout=3000)
                    if not box:
                        return {"success": False, "error": "无法获取滑块边界框"}
                    hx = box["x"] + box["width"] / 2
                    hy = box["y"] + box["height"] / 2

                # ── 计算拖拽距离（纯拼图模式）──────────────────────────
                if drag_distance is not None:
                    dist = float(drag_distance)
                    method = "manual"
                else:
                    # ★ 核心: 检测拼图缺口位置并计算拖拽距离
                    dist, method = await self._detect_puzzle_gap(
                        page, captcha_bounds, bg_selector, piece_selector, hx
                    )
                    if dist <= 0:
                        # 所有视觉方法失败时，用启发式估算
                        if captcha_bounds:
                            img_left  = captcha_bounds["x"] + 12
                            img_width = captcha_bounds["width"] - 25
                            pcts = [0.50, 0.65, 0.72, 0.58, 0.78, 0.42, 0.85]
                            pct  = pcts[(attempt - 1) % len(pcts)]
                            pct += random.uniform(-0.05, 0.05)
                            pct  = max(0.38, min(0.90, pct))
                            dist = (img_left + img_width * pct) - hx
                            dist = max(15.0, dist)
                            method = f"heuristic_bounds(pct={pct:.2f})"
                        else:
                            dist = random.randint(140, 230)
                            method = "heuristic_fallback"

                print(f"     拖拽距离: {dist:.1f}px  method={method}")

                # ── 执行人类轨迹拖拽 ──────────────────────────────────
                await self._human_track_drag(page, hx, hy, dist, tracks)
                await asyncio.sleep(0.9)

                # ── 判断是否通过 ──────────────────────────────────────
                if await self._check_puzzle_passed(page, captcha_bounds):
                    print(f"  ✅ [PuzzleCaptcha] 验证通过！dist={dist:.0f} method={method}")
                    return {"success": True, "method": method,
                            "distance": round(dist), "attempts": attempt}

                print("  ⚠️  [PuzzleCaptcha] 拼图未对齐，刷新重试...")
                try:
                    await self._try_refresh_captcha(page)
                except Exception as re:
                    print(f"  ⚠️ [PuzzleCaptcha] 刷新按钮失败 (不影响重试): {re}")
                await asyncio.sleep(1.2)

                # 重新定位 handle（刷新后位置可能变化）
                if captcha_bounds:
                    handle_pos = await self._find_handle_in_captcha(page, captcha_bounds)

            except Exception as e:
                print(f"  ❌ [PuzzleCaptcha] 第 {attempt} 次异常: {e}")
                if attempt == max_retries:
                    return {"success": False, "error": str(e), "attempts": attempt}
                await asyncio.sleep(1.0)

        return {"success": False, "error": f"拼图验证重试 {max_retries} 次后仍失败",
                "attempts": max_retries}

    # ── 拼图缺口检测（核心算法）────────────────────────────────────────

    async def _detect_puzzle_gap(
        self, page,
        captcha_bounds: Optional[Dict],
        bg_selector: Optional[str],
        piece_selector: Optional[str],
        handle_x: float,
    ) -> Tuple[float, str]:
        """
        ★ 拼图验证码核心: 识别缺口位置并计算精确拖拽距离。

        策略:
          1. 定位 bg(背景含缺口) 和 piece(拼图块) 两个 canvas/img 元素
          2. 分别截图（element.screenshot 避免图层叠加）
          3. 用多种方法识别缺口 x 坐标（ddddocr → OpenCV模板匹配 → Canny边缘检测）
          4. 获取拼图块当前页面 x 坐标
          5. 精确计算: dist = gap_page_x - piece_current_page_x

        关键修正: 拖拽距离 = 缺口在背景图中的x位置 - 拼图块当前x位置
                  （而非 gap_x - handle_x，因为拼图块和handle联动但位置不同）
        """
        try:
            import asyncio as _asyncio
            await _asyncio.sleep(0.3)  # 等待渲染完成

            # ── ★★★ v7.3 优先: 从 JS 组件直接提取缺口坐标 ★★★ ─────────
            # vue-slide-verify 等组件将缺口 x 存储在组件实例中 (this.x),
            # 直接读取比视觉检测更精确 (误差=0)。
            js_result = await self._extract_gap_from_js(page)
            if js_result is not None:
                js_gap = js_result.get("block_x", 0)
                js_drag = js_result.get("drag_distance", 0)  # 已经过缩放修正的拖拽距离
                if js_drag > 5:
                    ratio = js_result.get("ratio", 1.0)
                    print(f"  🎯 [JS提取] block_x={js_gap}px → 修正拖拽距离={js_drag:.1f}px "
                          f"(w={js_result.get('w','?')} ratio={ratio:.4f})")
                    return max(float(js_drag), 5.0), "js_extract"

            # ── 找 bg 和 piece 元素 ──────────────────────────────────────
            info = await self._find_puzzle_elements(page, captcha_bounds)
            bg_idx     = info.get("bg_idx")
            piece_idx  = info.get("piece_idx")
            bg_rect    = info.get("bg_rect")
            piece_rect = info.get("piece_rect")
            print(f"  🔎 [puzzle] 元素: bg={bg_idx} piece={piece_idx} 共{info.get('total',0)}个")

            if bg_idx is None or piece_idx is None:
                print("  ⚠️  [puzzle] 找不到 bg/piece 元素")
                return -1.0, "no_elements"

            # ── 分别提取图像 ─────────────────────────────────────────────
            bg_result    = await self._screenshot_captcha_element(page, captcha_bounds, bg_idx)
            piece_result = await self._screenshot_captcha_element(page, captcha_bounds, piece_idx)

            if not bg_result or not piece_result:
                bg_size = len(bg_result["bytes"]) if bg_result else 0
                pc_size = len(piece_result["bytes"]) if piece_result else 0
                print(f"  ⚠️  [puzzle] 截图失败 bg={bg_size}B piece={pc_size}B")
                return -1.0, "screenshot_fail"

            bg_bytes    = bg_result["bytes"]
            piece_bytes = piece_result["bytes"]
            bg_img_width = bg_result["img_width"]   # 实际图像宽度 (toDataURL=buffer宽, screenshot=CSS宽)

            print(f"  📷 [puzzle] bg={len(bg_bytes)}B (img_w={bg_img_width})  "
                  f"piece={len(piece_bytes)}B (img_w={piece_result['img_width']})")

            # ── ★★★ v7.2: 检测 piece 不透明区域并裁剪 ★★★ ──────────────
            # ddddocr 内部用 cv2.imdecode 读取图片, 透明像素变成黑色(0,0,0),
            # 这些虚假的黑色边框会拉偏模板匹配结果(gap_x 系统性偏小)。
            # 修复: 检测 piece 图像中的不透明边界框, 裁剪后再匹配。
            piece_opaque_left = 0   # 不透明区域左边缘在 piece 图像中的 x 偏移
            piece_cropped_bytes = piece_bytes  # 裁剪后的 piece (默认=原始)
            try:
                import cv2 as _cv2
                import numpy as _np
                pc_arr = _np.frombuffer(piece_bytes, _np.uint8)
                pc_rgba = _cv2.imdecode(pc_arr, _cv2.IMREAD_UNCHANGED)  # 保留 alpha 通道
                if pc_rgba is not None and pc_rgba.shape[2] == 4:
                    alpha = pc_rgba[:, :, 3]
                    # 找不透明像素 (alpha > 30) 的边界框
                    rows = _np.any(alpha > 30, axis=1)
                    cols = _np.any(alpha > 30, axis=0)
                    if _np.any(cols) and _np.any(rows):
                        col_indices = _np.where(cols)[0]
                        row_indices = _np.where(rows)[0]
                        x_min, x_max = col_indices[0], col_indices[-1]
                        y_min, y_max = row_indices[0], row_indices[-1]
                        piece_opaque_left = int(x_min)
                        # 裁剪到不透明区域 (保留 alpha 通道)
                        cropped = pc_rgba[y_min:y_max+1, x_min:x_max+1]
                        ok, buf = _cv2.imencode('.png', cropped)
                        if ok:
                            piece_cropped_bytes = buf.tobytes()
                            print(f"  ✂️  [piece crop] 不透明区域: x=[{x_min},{x_max}] "
                                  f"y=[{y_min},{y_max}] "
                                  f"opaque_left={piece_opaque_left}px "
                                  f"cropped={len(piece_cropped_bytes)}B")
                    else:
                        print("  ⚠️  [piece crop] 未检测到不透明像素, 使用原始图")
                elif pc_rgba is not None:
                    print(f"  ℹ️  [piece crop] 图像无 alpha 通道 (shape={pc_rgba.shape}), 跳过裁剪")
            except ImportError:
                print("  ℹ️  [piece crop] OpenCV 未安装, 跳过裁剪")
            except Exception as crop_e:
                print(f"  ⚠️  [piece crop] 裁剪异常: {crop_e}")

            # ── ★ 方法0 (优先): 亮度分析检测缺口 ★ ────────────────────
            # vue-slide-verify 的缺口区域有 rgba(255,255,255,0.7) 白色覆盖,
            # 亮度分析比模板匹配更精确 (不受 piece 形状/透明度干扰)
            gap_x_img = -1
            method_used = "unknown"
            try:
                brightness_x = self._detect_gap_by_brightness(bg_bytes)
                if brightness_x > 5:
                    gap_x_img = brightness_x
                    method_used = "brightness"
                    print(f"  🔍 [brightness] 缺口 x={gap_x_img}px (bg图像坐标)")
            except Exception as br_e:
                print(f"  ⚠️  [brightness] 失败: {br_e}")

            # ── 方法1: ddddocr slide_match ────────────────────────────────
            if gap_x_img <= 2:
                try:
                    from ddddocr import DdddOcr as _DdddOcr
                    try:
                        det = _DdddOcr(det=False, ocr=False, show_ad=False)
                    except TypeError:
                        det = _DdddOcr(det=False, ocr=False)

                    # ★ 用裁剪后的 piece (无透明黑边) 做匹配
                    res = det.slide_match(piece_cropped_bytes, bg_bytes, simple_target=True)
                    raw_gap_x = res["target"][0]
                    print(f"  🔍 [ddddocr] 原始缺口 x={raw_gap_x}px (裁剪后图片坐标)")

                    # ★★★ 坐标修正: ddddocr 返回的是裁剪后 piece 在 bg 中的位置,
                    #   即不透明区域左边缘应该在 bg 中的 x。
                    #   但我们需要的是 piece CANVAS 左边缘应该在 bg 中的位置,
                    #   所以要减去 opaque_left 偏移。
                    gap_x_img = raw_gap_x - piece_opaque_left
                    print(f"  📐 [ddddocr] 修正后 canvas_x={gap_x_img}px "
                          f"(raw={raw_gap_x} - opaque_left={piece_opaque_left})")

                    # x≈0 说明传参方向反了，交换重试
                    if gap_x_img <= 2 and raw_gap_x <= 2:
                        res2 = det.slide_match(bg_bytes, piece_cropped_bytes, simple_target=True)
                        gap2_raw = res2["target"][0]
                        print(f"  🔄 [ddddocr] 交换后 x={gap2_raw}px")
                        if gap2_raw > 2:
                            gap_x_img = gap2_raw - piece_opaque_left

                    if gap_x_img > 2:
                        method_used = "ddddocr"

                except ImportError:
                    print("  ℹ️  [ddddocr] 未安装，尝试 OpenCV 方法")
                except Exception as e:
                    print(f"  ⚠️  [ddddocr] 失败: {e}，尝试 OpenCV 方法")

            # ── 方法2: OpenCV 模板匹配（Canny边缘 + 模板匹配）──────────
            if gap_x_img <= 2:
                try:
                    # ★ 使用裁剪后的 piece 避免黑色透明边框干扰模板匹配
                    raw_cv = self._cv_detect_puzzle_gap(bg_bytes, piece_cropped_bytes)
                    if raw_cv > 2:
                        gap_x_img = raw_cv
                        method_used = "cv_template_match"
                        print(f"  🔍 [OpenCV] 缺口 x={gap_x_img}px (图片坐标)")
                except Exception as cv_e:
                    print(f"  ⚠️  [OpenCV] 失败: {cv_e}")

            # ── 方法3: 纯 Canny 边缘检测找缺口矩形 ─────────────────────
            if gap_x_img <= 2:
                try:
                    gap_x_img = self._cv_canny_detect_puzzle_gap(bg_bytes)
                    if gap_x_img > 2:
                        method_used = "cv_canny"
                        print(f"  🔍 [Canny] 缺口 x={gap_x_img}px (图片坐标)")
                except Exception as canny_e:
                    print(f"  ⚠️  [Canny] 失败: {canny_e}")

            # ── 方法4: 像素列方差检测（特征突变列 = 缺口边缘）─────────
            if gap_x_img <= 2:
                try:
                    gap_x_img = self._cv_variance_detect_puzzle_gap(bg_bytes)
                    if gap_x_img > 2:
                        method_used = "cv_variance"
                        print(f"  🔍 [Variance] 缺口 x={gap_x_img}px (图片坐标)")
                except Exception as var_e:
                    print(f"  ⚠️  [Variance] 失败: {var_e}")

            if gap_x_img <= 2:
                print("  ⚠️  [puzzle] 所有视觉方法均失败，降级到启发式")
                return -1.0, "all_methods_failed"

            # ── ★★★ v7.2: 统一的不透明偏移修正 ★★★ ──────────────────────
            # 所有检测方法返回的 gap_x_img 都是 "缺口形状" 或 "裁剪后piece" 在 bg 中的位置。
            # 对于 ddddocr: 已在上面减去了 piece_opaque_left (canvas 位置)
            # 对于 OpenCV template: 同上 (使用了裁剪后的 piece, 返回值也是形状位置)
            #   → 需要减 piece_opaque_left 换算成 canvas 位置
            # 对于 Canny/Variance: 找的是 bg 中缺口形状的左边缘
            #   → 也需要减 piece_opaque_left 换算成 canvas 位置
            #
            # ddddocr 的修正已在上面完成。对其他方法统一修正:
            if method_used != "ddddocr" and piece_opaque_left > 0:
                print(f"  📐 [{method_used}] 修正 opaque offset: "
                      f"{gap_x_img} - {piece_opaque_left} = {gap_x_img - piece_opaque_left}")
                gap_x_img = gap_x_img - piece_opaque_left

            # ── 换算到页面拖拽距离 ───────────────────────────────────────
            # ★★★ v7.2 修复: 统一的坐标空间换算公式 ★★★
            #
            #   gap_x_img 是在提取图像自身坐标系中的值:
            #     - canvas.toDataURL() → 图像宽度 = canvas.width (内部缓冲区分辨率)
            #     - loc.screenshot()   → 图像宽度 = CSS display width
            #
            #   通用换算公式:
            #     gap_page_x = bg_rect.left + gap_x_img * (display_width / img_width)
            #
            #   当 toDataURL: display_w=310, img_w=340 → scale=0.91 (缩小)
            #   当 screenshot: display_w=310, img_w=310 → scale=1.0 (不缩放)
            #   两种情况都正确!
            if bg_rect:
                display_w = bg_rect["width"]
                scale = display_w / bg_img_width if bg_img_width > 0 else 1.0
                gap_page_x = bg_rect["left"] + gap_x_img * scale
                print(f"  📐 [scale] display_w={display_w:.0f} img_w={bg_img_width} "
                      f"scale={scale:.3f}")
            else:
                gap_page_x = (captcha_bounds["x"] + 8 + gap_x_img) if captcha_bounds else handle_x + gap_x_img

            # ★ 用拼图块的当前 left 位置计算距离（比 handle_x 更精确）
            if piece_rect:
                piece_current_x = piece_rect["left"]
                dist = gap_page_x - piece_current_x
                print(f"  ✅ [{method_used}] gap_page_x={gap_page_x:.1f} "
                      f"piece_x={piece_current_x:.1f} dist={dist:.1f}px")
            else:
                dist = gap_page_x - handle_x
                print(f"  ✅ [{method_used}] gap_page_x={gap_page_x:.1f} "
                      f"handle_x={handle_x:.1f} dist={dist:.1f}px (fallback to handle)")

            # ── ★★★ v7.3: vue-slide-verify 滑块-拼图非线性缩放修正 ★★★ ──
            # vue-slide-verify 源码:
            #   blockLeft = ((w - 40 - 20) / (w - 40)) * moveX
            # 即拼图移动量 < 鼠标拖拽量。视觉检测得到的 dist 是拼图需要移动的距离(=block_x),
            # 但实际需要拖拽的鼠标距离 = dist / ratio = dist * (w-40)/(w-60)
            # 只对已知是 slide-verify 的组件做此修正(通过检测 DOM class 判断)
            try:
                is_slide_verify = await page.evaluate("""() => {
                    const el = document.querySelector(
                        '.slide-verify, [class*="slide-verify"]'
                    );
                    if (!el) return null;
                    // 从 Vue 实例读取 w
                    let node = el;
                    for (let d = 0; d < 5 && node; d++) {
                        if (node.__vue__) {
                            const vm = node.__vue__;
                            const w = vm.$data?.w ?? vm.w ?? null;
                            return {is_slide_verify: true, w: w || 310};
                        }
                        node = node.parentElement;
                    }
                    return {is_slide_verify: true, w: 310};
                }""")
                if is_slide_verify and is_slide_verify.get("is_slide_verify"):
                    w = is_slide_verify.get("w", 310)
                    ratio = (w - 60) / (w - 40) if (w - 40) > 0 else 1.0
                    if 0 < ratio < 1:
                        old_dist = dist
                        dist = dist / ratio  # 放大拖拽距离
                        print(f"  📐 [slide-verify缩放] w={w} ratio={ratio:.4f} "
                              f"dist: {old_dist:.1f} → {dist:.1f}px (+{dist-old_dist:.1f})")
            except Exception:
                pass

            return max(dist, 5.0), method_used

        except Exception as e:
            print(f"  ❌ [puzzle] 识别异常: {e}")
            import traceback as _tb; _tb.print_exc()
            return -1.0, "gap_detect_error"

    # ── 拼图元素定位 ──────────────────────────────────────────────────

    async def _find_puzzle_elements(self, page, captcha_bounds: Optional[Dict]) -> Dict:
        """
        在验证码区域内找 bg(背景含缺口) 和 piece(拼图块) 元素。

        ★ 针对拼图验证码优化的识别策略:
          1. class 含 'bg'/'background'/'verify-img' → bg；含 'block'/'piece'/'jigsaw'/'puzzle' → piece
          2. 面积最大 → bg；绝对定位/面积较小 → piece
          3. 同尺寸 canvas: DOM 顺序靠前 = bg，靠后 = piece
          4. ★ 新增: 检测 z-index，高层 = piece（拼图块浮在背景上方）
          5. ★ 新增: 返回 piece_rect（拼图块当前页面坐标，用于精确距离计算）
        """
        if not captcha_bounds:
            return {}
        result = await page.evaluate("""(bounds) => {
            const {x:bx,y:by,width:bw,height:bh} = bounds;
            // 只在图片区域（上 78%）内找 canvas/img，排除底部滑动条区域
            const imgAreaBottom = by + bh * 0.78;
            const els = [...document.querySelectorAll('img,canvas')].filter(el => {
                const r = el.getBoundingClientRect();
                const s = window.getComputedStyle(el);
                if (s.display==='none'||s.visibility==='hidden') return false;
                const cx=r.left+r.width/2, cy=r.top+r.height/2;
                return cx>=bx-5&&cx<=bx+bw+5&&cy>=by-5&&cy<=imgAreaBottom
                    && r.width>15&&r.height>15;
            }).map((el,i) => {
                const r = el.getBoundingClientRect();
                const s = window.getComputedStyle(el);
                const cls = (typeof el.className==='string'?el.className:'').toLowerCase();
                const tag = el.tagName.toLowerCase();
                const zIdx = parseInt(s.zIndex) || 0;
                return {
                    i, cls, tag,
                    left:r.left, top:r.top, width:r.width, height:r.height,
                    area:r.width*r.height,
                    canvas_w: el.width||0,
                    canvas_h: el.height||0,
                    pos: s.position,
                    zIndex: zIdx,
                    isBg:    /bg|background|verify-img|slide-verify-canvas/.test(cls) || r.width>bw*0.7,
                    isPiece: /block|piece|target|jigsaw|puzzle/.test(cls)
                             || (s.position==='absolute' && r.width < bw*0.5)
                };
            });

            const sorted = [...els].sort((a,b)=>b.area-a.area);
            let bgIdx=null, pieceIdx=null;

            // 方法1: 通过 class 名精确匹配
            for (const el of sorted) {
                if (bgIdx===null && el.isBg && !el.isPiece) bgIdx=el.i;
            }
            for (const el of sorted) {
                if (pieceIdx===null && el.isPiece && el.i!==bgIdx) pieceIdx=el.i;
            }

            // 方法2: 面积差异——最大的是 bg，较小的是 piece
            if (bgIdx===null && sorted.length>0) bgIdx=sorted[0].i;
            if (pieceIdx===null && sorted.length>1) {
                const others=sorted.filter(e=>e.i!==bgIdx);
                if (others.length>0) pieceIdx=others[0].i;
            }

            // 方法3: 两个 canvas 尺寸几乎相同（slide-verify 常见情况）
            // → DOM 顺序靠前的是 bg（先绘制），靠后的是 piece
            // → 或 z-index 更高的是 piece
            if (bgIdx!==null && pieceIdx!==null) {
                const bgEl = els.find(e=>e.i===bgIdx);
                const pcEl = els.find(e=>e.i===pieceIdx);
                if (bgEl && pcEl) {
                    const sameSize = Math.abs(bgEl.width-pcEl.width)<5 && Math.abs(bgEl.height-pcEl.height)<5;
                    if (sameSize) {
                        // z-index 更高的是 piece（浮在上层）
                        if (pcEl.zIndex < bgEl.zIndex) {
                            const tmp = bgIdx; bgIdx = pieceIdx; pieceIdx = tmp;
                        }
                        // z-index 相同时，DOM 序号小 = bg，大 = piece
                        else if (pcEl.zIndex === bgEl.zIndex && bgIdx > pieceIdx) {
                            const tmp = bgIdx; bgIdx = pieceIdx; pieceIdx = tmp;
                        }
                    }
                }
            }

            // ★★★ v7.2 最终修正: 基于水平位置确定 piece/bg ★★★
            // 核心规则: 拼图块(piece)初始位于左侧，缺口(gap)在背景图(bg)的右侧区域。
            // 因此 left 值更小的 = piece，left 值更大的(或尺寸更大铺满区域的) = bg。
            // 当两个元素位置重叠(piece浮在bg上方)时:
            //   面积更大/宽度更大的 = bg, 面积更小/位置偏左的 = piece
            if (bgIdx!==null && pieceIdx!==null && bgIdx!==pieceIdx) {
                const bgEl2 = els.find(e=>e.i===bgIdx);
                const pcEl2 = els.find(e=>e.i===pieceIdx);
                if (bgEl2 && pcEl2) {
                    // 情况A: 两个元素尺寸差异明显 (非 same-size canvas)
                    //   较小的那个就是 piece, 但还要验证它在左侧
                    const sameSize2 = Math.abs(bgEl2.width-pcEl2.width)<5 && Math.abs(bgEl2.height-pcEl2.height)<5;
                    if (!sameSize2) {
                        // 如果当前 bg 的面积反而更小 → 说明标记反了
                        if (bgEl2.area < pcEl2.area) {
                            const tmp = bgIdx; bgIdx = pieceIdx; pieceIdx = tmp;
                        }
                    }
                    // 情况B: 两个同尺寸 canvas
                    // 此时 piece 通常 left 值更小(靠左), 或者 z-index 更高(浮在上层)
                    // 前面的 z-index/DOM 顺序逻辑已处理过，这里做最后的位置校验
                    else {
                        const bgFinal = els.find(e=>e.i===bgIdx);
                        const pcFinal = els.find(e=>e.i===pieceIdx);
                        // 如果 piece 反而在右侧而 bg 在左侧 → 交换
                        // 但注意: 同尺寸 canvas 叠放时 left 可能相同, 只有明确不同时才交换
                        if (pcFinal && bgFinal && pcFinal.left > bgFinal.left + 20) {
                            const tmp = bgIdx; bgIdx = pieceIdx; pieceIdx = tmp;
                        }
                    }
                }
            }

            const bgEl=els.find(e=>e.i===bgIdx);
            const pcEl=els.find(e=>e.i===pieceIdx);
            return {
                bg_idx:bgIdx, piece_idx:pieceIdx, total:els.length,
                bg_rect: bgEl ? {left:bgEl.left,top:bgEl.top,
                                  width:bgEl.width,height:bgEl.height,
                                  canvas_w:bgEl.canvas_w||bgEl.width} : null,
                piece_rect: pcEl ? {left:pcEl.left,top:pcEl.top,
                                     width:pcEl.width,height:pcEl.height} : null,
                debug: els.map(e=>({i:e.i,cls:e.cls.slice(0,30),tag:e.tag,
                    w:Math.round(e.width),h:Math.round(e.height),
                    pos:e.pos,z:e.zIndex,isBg:e.isBg,isPiece:e.isPiece}))
            };
        }""", captcha_bounds)
        if result and result.get("debug"):
            print(f"  🔬 [puzzle] 元素: {result['debug']}")
        return result or {}

    # ── ★★★ v7.3: JS 直接提取缺口位置 ★★★ ────────────────────────────

    async def _extract_gap_from_js(self, page) -> Optional[Dict]:
        """
        ★ v7.3: 从 JavaScript 组件实例中直接提取缺口坐标并计算精确拖拽距离。

        vue-slide-verify 关键源码:
          handleMoveEvent(e) {
              let moveX = e.clientX - this.originX;
              let blockLeft = ((this.w - 40 - 20) / (this.w - 40)) * moveX;
              this.block.style.left = blockLeft + 'px';
          }
          verify() {
              return Math.abs(this.block.style.left - this.block_x) < this.accuracy;
          }

        block_x 是拼图目标位置，但 blockLeft = ratio * moveX，
        所以真正的鼠标拖拽距离 = block_x / ratio = block_x * (w-40) / (w-60)

        Returns:
            dict: {"block_x": float, "drag_distance": float, "scale_info": str, ...}
            drag_distance 是已经过缩放修正的鼠标拖拽距离（可直接传给 _human_track_drag）
        """
        try:
            result = await page.evaluate("""() => {
                // ★ 策略1: 从 Vue 2/3 组件实例读取 block_x 和 w
                const containers = document.querySelectorAll(
                    '.slide-verify, [class*="slide-verify"], [class*="slider-verify"]'
                );
                for (const el of containers) {
                    let node = el;
                    for (let depth = 0; depth < 8 && node; depth++) {
                        // Vue 2
                        if (node.__vue__) {
                            const vm = node.__vue__;
                            const data = vm.$data || vm;

                            // 找 block_x (目标位置)
                            let blockX = null;
                            for (const key of ['block_x', 'blockX', 'x', 'puzzleX',
                                               'targetX', 'gapX', 'slotX', 'posX']) {
                                const v = data[key] ?? vm[key];
                                if (typeof v === 'number' && v > 5 && v < 500) {
                                    blockX = v;
                                    break;
                                }
                            }
                            if (blockX === null) {
                                // 遍历 $data
                                for (const [k, v] of Object.entries(data)) {
                                    if (typeof v === 'number' && v > 20 && v < 400
                                        && /x|pos|gap|slot|block|target|puzzle/i.test(k)) {
                                        blockX = v;
                                        break;
                                    }
                                }
                            }

                            if (blockX === null) { node = node.parentElement; continue; }

                            // 找 w (canvas 宽度)
                            let w = data.w ?? vm.w ?? null;
                            if (typeof w !== 'number' || w < 100) {
                                // 从 canvas 元素推断
                                const canvas = el.querySelector('canvas');
                                if (canvas) {
                                    w = canvas.getBoundingClientRect().width || canvas.width;
                                }
                            }
                            w = w || 310;

                            // 找滑块按钮宽度 (默认40) 和偏移 (默认20)
                            let sliderBtnW = 40;
                            let blockOffset = 20;
                            // 尝试从 props 或 data 读取
                            if (typeof data.sliderWidth === 'number') sliderBtnW = data.sliderWidth;
                            if (typeof vm.$props?.sliderWidth === 'number') sliderBtnW = vm.$props.sliderWidth;

                            // ★★★ 核心: 反算拖拽距离 ★★★
                            // blockLeft = ((w - sliderBtnW - blockOffset) / (w - sliderBtnW)) * moveX
                            // → moveX = blockX * (w - sliderBtnW) / (w - sliderBtnW - blockOffset)
                            const denominator = w - sliderBtnW - blockOffset;
                            const numerator = w - sliderBtnW;
                            let dragDistance;
                            if (denominator > 0 && numerator > 0) {
                                const ratio = denominator / numerator;
                                dragDistance = blockX / ratio;  // = blockX * numerator / denominator
                            } else {
                                dragDistance = blockX;  // 无缩放
                            }

                            // 也读取 accuracy (验证容差，一般 3~10)
                            const accuracy = data.accuracy ?? vm.accuracy ?? 5;

                            return {
                                block_x: blockX,
                                drag_distance: dragDistance,
                                w: w,
                                slider_btn_w: sliderBtnW,
                                block_offset: blockOffset,
                                ratio: denominator > 0 ? (denominator / numerator) : 1.0,
                                accuracy: accuracy,
                                source: 'vue2',
                                depth: depth
                            };
                        }
                        // Vue 3
                        if (node.__vue_app__) {
                            try {
                                const root = node.__vue_app__._instance;
                                const state = root?.setupState || root?.data || {};
                                const blockX = state.block_x || state.blockX || state.x;
                                if (typeof blockX === 'number' && blockX > 5) {
                                    const w = state.w || 310;
                                    const ratio = (w - 60) / (w - 40);
                                    return {
                                        block_x: blockX,
                                        drag_distance: blockX / ratio,
                                        w: w, ratio: ratio,
                                        source: 'vue3', depth: depth
                                    };
                                }
                            } catch(e) {}
                        }
                        node = node.parentElement;
                    }
                }

                // ★ 策略2: 从 React fiber 读取
                const reactContainers = document.querySelectorAll(
                    '[class*="slide"], [class*="captcha"], [class*="verify"]'
                );
                for (const el of reactContainers) {
                    const fiberKey = Object.keys(el).find(k =>
                        k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')
                    );
                    if (fiberKey) {
                        try {
                            let fiber = el[fiberKey];
                            for (let d = 0; d < 10 && fiber; d++) {
                                const state = fiber.memoizedState || fiber.memoizedProps;
                                if (state && typeof state.x === 'number' && state.x > 5) {
                                    return {
                                        block_x: state.x,
                                        drag_distance: state.x,  // React 通常 1:1
                                        source: 'react'
                                    };
                                }
                                fiber = fiber.return;
                            }
                        } catch(e) {}
                    }
                }

                return null;
            }""")
            if result and result.get("drag_distance"):
                print(f"  🎯 [JS] block_x={result['block_x']} "
                      f"w={result.get('w','?')} "
                      f"ratio={result.get('ratio', '?'):.4f} "
                      f"drag={result['drag_distance']:.1f}px "
                      f"source={result.get('source','?')}")
                return result
            else:
                print("  ℹ️  [JS] 未找到组件缺口坐标, 回退到视觉检测")
                return None
        except Exception as e:
            print(f"  ⚠️  [JS] 提取异常: {e}")
            return None

    def _detect_gap_by_brightness(self, bg_bytes: bytes) -> float:
        """
        ★ v7.3: 通过亮度分析检测 bg 中的缺口位置。

        vue-slide-verify 在 bg canvas 上用 rgba(255,255,255,0.7~0.8) 填充缺口区域,
        形成一个比周围明显更亮的矩形区域。通过逐列亮度分析可精确定位。

        Returns: 缺口左边缘的 x 坐标 (bg 图像像素坐标), 失败返回 -1.0
        """
        try:
            import cv2
            import numpy as np

            arr = np.frombuffer(bg_bytes, np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
            if img is None:
                return -1.0

            h, w = img.shape
            if w < 50 or h < 30:
                return -1.0

            # 计算每列的平均亮度 (排除上下 10% 边缘避免干扰)
            margin = max(3, h // 10)
            roi = img[margin:h - margin, :]
            col_brightness = np.mean(roi.astype(np.float64), axis=0)

            # 全局中位数作为基准
            median_b = np.median(col_brightness)
            # 亮度超过 (median + gap_boost) 的列被标记为 "亮"
            # gap 区域通常比背景亮 15-40 个灰度级
            gap_boost = max(8, (255 - median_b) * 0.12)
            threshold = median_b + gap_boost

            bright = col_brightness > threshold

            # 找连续亮区域 (宽度在 piece 合理范围: 25~80px)
            regions = []
            start = None
            for i in range(w):
                if bright[i]:
                    if start is None:
                        start = i
                elif start is not None:
                    width = i - start
                    if 25 <= width <= 80:
                        avg_b = float(np.mean(col_brightness[start:i]))
                        regions.append((start, width, avg_b))
                    start = None
            if start is not None:
                width = w - start
                if 25 <= width <= 80:
                    avg_b = float(np.mean(col_brightness[start:w]))
                    regions.append((start, width, avg_b))

            if not regions:
                print(f"  ⚠️  [brightness] 未找到亮区域 (median={median_b:.0f} threshold={threshold:.0f})")
                return -1.0

            # 取亮度最高的区域
            regions.sort(key=lambda r: r[2], reverse=True)
            gap_x, gap_w, gap_b = regions[0]
            print(f"  💡 [brightness] 亮区域: x={gap_x} w={gap_w} brightness={gap_b:.0f} "
                  f"(baseline={median_b:.0f} +{gap_b - median_b:.0f}) 共{len(regions)}个候选")
            return float(gap_x)

        except ImportError:
            print("  ℹ️  [brightness] OpenCV 未安装, 跳过")
            return -1.0
        except Exception as e:
            print(f"  ⚠️  [brightness] 检测异常: {e}")
            return -1.0

    async def _screenshot_captcha_element(
        self, page, captcha_bounds: Optional[Dict], target_idx: int
    ) -> Optional[Dict]:
        """
        对验证码区域内第 target_idx 个 img/canvas 元素提取图像。

        ★★★ v7.2 核心修复: 对 canvas 元素使用 toDataURL() 提取原始缓冲区数据,
        避免 loc.screenshot() 捕获屏幕合成像素导致的图层污染。

        slide-verify 组件中 piece canvas 以 position:absolute 浮在 bg canvas 上方,
        loc.screenshot(bg) 会将 piece 像素"烘焙"到 bg 截图中,
        导致模板匹配在 (0,0) 处得到完美分数 (1.000), 完全无法检测真正的缺口。

        修复后:
          - canvas 元素 → toDataURL() → 返回纯净的单层缓冲区数据 (不含其他图层)
          - img 元素 → loc.screenshot() → 正常截图
          - 返回 {"bytes": ..., "img_width": ...} 供调用方计算正确的坐标缩放比

        Returns:
            dict: {"bytes": bytes, "img_width": int} 或 None
            img_width 是提取图像的实际像素宽度:
              - canvas.toDataURL() → canvas.width (内部缓冲区分辨率)
              - loc.screenshot() → CSS display width (DPR=1 时)
        """
        if not captcha_bounds:
            return None
        try:
            # ★★★ 优先尝试 canvas.toDataURL() 提取纯净缓冲区 ★★★
            canvas_data = await page.evaluate("""([bounds, localIdx]) => {
                const {x:bx,y:by,width:bw,height:bh} = bounds;
                const imgAreaBottom = by + bh * 0.78;
                const els = [...document.querySelectorAll('img,canvas')].filter(el => {
                    const r=el.getBoundingClientRect();
                    const s=window.getComputedStyle(el);
                    if(s.display==='none'||s.visibility==='hidden') return false;
                    const cx=r.left+r.width/2, cy=r.top+r.height/2;
                    return cx>=bx-5&&cx<=bx+bw+5&&cy>=by-5&&cy<=imgAreaBottom
                        &&r.width>15&&r.height>15;
                });
                const el = els[localIdx];
                if (!el) return null;

                // canvas 元素: 用 toDataURL 提取原始缓冲区
                if (el.tagName === 'CANVAS') {
                    try {
                        const dataUrl = el.toDataURL('image/png');
                        if (dataUrl && dataUrl.length > 100) {
                            return {
                                type: 'canvas_buffer',
                                data: dataUrl.split(',')[1],
                                img_width: el.width,       // canvas 内部缓冲区宽度
                                display_width: el.getBoundingClientRect().width
                            };
                        }
                    } catch(e) {
                        // canvas 可能被 CORS 污染 (tainted), 回退到截图
                        return {type: 'tainted', tag: el.tagName};
                    }
                }

                // img 元素或 canvas toDataURL 失败: 返回索引供截图
                const allEls = [...document.querySelectorAll('img,canvas')];
                const globalIdx = allEls.indexOf(el);
                const r = el.getBoundingClientRect();
                return {
                    type: 'need_screenshot',
                    global_idx: globalIdx,
                    display_width: r.width,
                    rect: {x:r.left,y:r.top,width:r.width,height:r.height}
                };
            }""", [captcha_bounds, target_idx])

            if not canvas_data:
                return None

            # 情况1: canvas.toDataURL() 成功 — 纯净缓冲区数据
            if canvas_data.get("type") == "canvas_buffer":
                import base64
                raw_bytes = base64.b64decode(canvas_data["data"])
                img_width = canvas_data["img_width"]
                print(f"  📷 [toDataURL] idx={target_idx} 提取 canvas 缓冲区: "
                      f"buffer_w={img_width} display_w={canvas_data['display_width']:.0f}")
                if raw_bytes and len(raw_bytes) > 100:
                    return {"bytes": raw_bytes, "img_width": img_width}

            # 情况2: img 元素或 tainted canvas — 用 Playwright 截图
            if canvas_data.get("type") in ("need_screenshot", "tainted"):
                global_idx = canvas_data.get("global_idx", -1)
                display_width = int(canvas_data.get("display_width", 0))

                if global_idx >= 0:
                    loc = page.locator("img,canvas").nth(global_idx)
                    try:
                        shot = await loc.screenshot(timeout=3000)
                        if shot and len(shot) > 100:
                            print(f"  📷 [screenshot] idx={target_idx} 截图: "
                                  f"display_w={display_width}")
                            return {"bytes": shot, "img_width": display_width}
                    except Exception:
                        pass

                # 最后 fallback: page.screenshot(clip)
                rect = canvas_data.get("rect")
                if rect:
                    shot = await page.screenshot(clip=rect)
                    if shot and len(shot) > 100:
                        return {"bytes": shot, "img_width": display_width or int(rect["width"])}

        except Exception as e:
            print(f"  ⚠️ [screenshot_el] idx={target_idx} 异常: {e}")
        return None

    # 旧接口保留空壳（兼容外部可能的调用）
    async def _grab_captcha_image(self, page, captcha_bounds, selector, role="bg"):
        return None

    async def _get_bg_image_rect(self, page, captcha_bounds, bg_selector):
        return None

    # ── OpenCV 拼图缺口检测方法 ──────────────────────────────────────

    def _cv_detect_puzzle_gap(self, bg_bytes: bytes, piece_bytes: bytes) -> float:
        """
        用 OpenCV 多策略检测拼图缺口 x 坐标:
          策略A: Canny 边缘 + 模板匹配（经典方法）
          策略B: 灰度图直接模板匹配（piece 纹理可能更鲜明）
          策略C: 颜色差异模板匹配（缺口区域通常比周围暗）
        """
        import cv2
        import numpy as np

        bg_arr = np.frombuffer(bg_bytes, np.uint8)
        pc_arr = np.frombuffer(piece_bytes, np.uint8)
        bg_img = cv2.imdecode(bg_arr, cv2.IMREAD_GRAYSCALE)
        pc_img = cv2.imdecode(pc_arr, cv2.IMREAD_GRAYSCALE)

        if bg_img is None or pc_img is None:
            return -1.0

        # 确保模板不大于背景
        if pc_img.shape[0] > bg_img.shape[0] or pc_img.shape[1] > bg_img.shape[1]:
            # 尝试缩放 piece 到合理尺寸
            scale_h = bg_img.shape[0] / pc_img.shape[0] * 0.8
            scale_w = bg_img.shape[1] / pc_img.shape[1] * 0.4
            scale = min(scale_h, scale_w)
            if scale < 0.1:
                return -1.0
            pc_img = cv2.resize(pc_img, None, fx=scale, fy=scale)

        best_x = -1.0
        best_val = -1.0

        # 策略A: Canny 边缘 + 模板匹配
        try:
            bg_edge = cv2.Canny(bg_img, 100, 200)
            pc_edge = cv2.Canny(pc_img, 100, 200)
            if pc_edge.shape[0] <= bg_edge.shape[0] and pc_edge.shape[1] <= bg_edge.shape[1]:
                result = cv2.matchTemplate(bg_edge, pc_edge, cv2.TM_CCOEFF_NORMED)
                _, max_val, _, max_loc = cv2.minMaxLoc(result)
                print(f"  📐 [cv_edge] max_val={max_val:.3f} loc={max_loc}")
                if max_val > best_val and max_val > 0.15:
                    best_val = max_val
                    best_x = float(max_loc[0])
        except Exception as e:
            print(f"  ⚠️ [cv_edge] 失败: {e}")

        # 策略B: 灰度图直接模板匹配
        try:
            if pc_img.shape[0] <= bg_img.shape[0] and pc_img.shape[1] <= bg_img.shape[1]:
                result = cv2.matchTemplate(bg_img, pc_img, cv2.TM_CCOEFF_NORMED)
                _, max_val, _, max_loc = cv2.minMaxLoc(result)
                print(f"  📐 [cv_gray] max_val={max_val:.3f} loc={max_loc}")
                if max_val > best_val and max_val > 0.15:
                    best_val = max_val
                    best_x = float(max_loc[0])
        except Exception as e:
            print(f"  ⚠️ [cv_gray] 失败: {e}")

        return best_x

    def _cv_canny_detect_puzzle_gap(self, bg_bytes: bytes) -> float:
        """
        纯 Canny 边缘检测: 在背景图中找拼图缺口的 x 坐标。
        拼图缺口特征: 一个较大的、接近正方形的轮廓区域，通常在图片右半部分。
        """
        import cv2
        import numpy as np

        bg_arr = np.frombuffer(bg_bytes, np.uint8)
        bg_img = cv2.imdecode(bg_arr, cv2.IMREAD_GRAYSCALE)
        if bg_img is None:
            return -1.0

        h, w = bg_img.shape
        blurred = cv2.GaussianBlur(bg_img, (5, 5), 0)
        edges = cv2.Canny(blurred, 50, 150)

        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        # 拼图缺口特征: 宽高比接近1:1(正方形)，尺寸在背景图的10%-50%
        candidates = []
        for c in contours:
            x, y, cw, ch = cv2.boundingRect(c)
            if 20 < cw < w * 0.5 and 20 < ch < h * 0.7:
                if x > w * 0.08:  # 缺口通常不在最左侧
                    aspect = min(cw, ch) / max(cw, ch) if max(cw, ch) > 0 else 0
                    area = cw * ch
                    # 拼图块通常接近正方形，aspect > 0.5
                    if aspect > 0.4:
                        score = area * aspect  # 面积 × 方正度
                        candidates.append((x, y, cw, ch, score))

        if not candidates:
            return -1.0

        candidates.sort(key=lambda c: c[4], reverse=True)
        gap_x = candidates[0][0]
        print(f"  📐 [canny] 候选缺口: x={gap_x} w={candidates[0][2]} h={candidates[0][3]}")
        return float(gap_x)

    def _cv_variance_detect_puzzle_gap(self, bg_bytes: bytes) -> float:
        """
        ★ 新增方法: 像素列方差突变检测。
        拼图缺口边缘处，垂直方向的像素值会有显著突变。
        通过计算每一列像素的方差变化率来定位缺口左边缘。
        """
        import cv2
        import numpy as np

        bg_arr = np.frombuffer(bg_bytes, np.uint8)
        bg_img = cv2.imdecode(bg_arr, cv2.IMREAD_GRAYSCALE)
        if bg_img is None:
            return -1.0

        h, w = bg_img.shape
        if w < 50 or h < 30:
            return -1.0

        # 对中间区域（去掉上下边缘）计算每列的拉普拉斯能量
        margin_y = h // 6
        roi = bg_img[margin_y:h - margin_y, :]

        # 拉普拉斯算子突出边缘
        lap = cv2.Laplacian(roi, cv2.CV_64F)
        col_energy = np.mean(np.abs(lap), axis=0)

        # 用滑窗平滑后找能量突变点（缺口边缘处能量突增）
        kernel_size = max(3, w // 50)
        smoothed = np.convolve(col_energy, np.ones(kernel_size) / kernel_size, mode='same')

        # 差分找上升沿
        diff = np.diff(smoothed)

        # 只在图片中间区域找（排除左右边缘）
        search_start = int(w * 0.15)
        search_end   = int(w * 0.90)
        search_diff  = diff[search_start:search_end]

        if len(search_diff) == 0:
            return -1.0

        # 找差分最大值点（能量突增 = 缺口左边缘）
        peak_idx = np.argmax(search_diff) + search_start
        peak_val = diff[peak_idx]

        # 阈值: 差分峰值应高于均值的 2 倍
        mean_diff = np.mean(np.abs(diff[search_start:search_end]))
        if peak_val < mean_diff * 1.5:
            return -1.0

        print(f"  📐 [variance] 能量突变: x={peak_idx} peak={peak_val:.1f} mean={mean_diff:.1f}")
        return float(peak_idx)

    # ── 人类轨迹库 ──────────────────────────────────────────────────────

    def _load_slider_tracks(self) -> list:
        """
        加载 slider_tracks.json。
        先找脚本同级目录，再找 cwd，找不到则用内置默认轨迹。
        """
        import json as _json, os as _os
        candidates = [
            _os.path.join(self._script_dir if hasattr(self, '_script_dir')
                          else _os.path.dirname(_os.path.abspath(__file__)),
                          "slider_tracks.json"),
            _os.path.join(_os.getcwd(), "slider_tracks.json"),
        ]
        for path in candidates:
            if _os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        tracks = _json.load(f)
                    print(f"  📂 [SliderTracks] 已加载 {len(tracks)} 条轨迹: {path}")
                    return tracks
                except Exception as e:
                    print(f"  ⚠️ [SliderTracks] 加载失败 {path}: {e}")
        # 内置最小轨迹（保底）
        return [{
            "id": "builtin",
            "points": [
                {"t": 0,   "x": 0,   "y": 0},
                {"t": 60,  "x": 20,  "y": 1},
                {"t": 120, "x": 60,  "y": 1},
                {"t": 200, "x": 120, "y": 0},
                {"t": 300, "x": 180, "y": -1},
                {"t": 400, "x": 210, "y": 0},
                {"t": 500, "x": 212, "y": 0},
            ]
        }]

    async def _human_track_drag(
        self, page, start_x: float, start_y: float,
        target_dist: float, tracks: list
    ):
        """
        从轨迹库随机选一条，等比缩放 X 轴到 target_dist 后执行拖拽。
        Y 轴保持原始偏移（体现真实的上下抖动），叠加少量随机噪声。

        ★ 针对拼图验证码优化: 终点附近减速更平滑，模拟精确对齐的手感。
        """
        import asyncio, random

        track = random.choice(tracks)
        points = track["points"]
        if not points:
            return

        max_x = max(p["x"] for p in points)
        if max_x <= 0:
            max_x = 212

        scale = target_dist / max_x
        total_dur_ms = track.get("duration_ms",
                                  points[-1]["t"] - points[0]["t"] or 600)

        await page.mouse.move(start_x, start_y)
        await asyncio.sleep(random.uniform(0.08, 0.18))
        await page.mouse.down()
        await asyncio.sleep(random.uniform(0.06, 0.14))

        prev_t = 0
        for pt in points:
            px = start_x + pt["x"] * scale
            py = start_y + pt["y"] + random.uniform(-0.5, 0.5)
            await page.mouse.move(px, py)

            dt = pt["t"] - prev_t
            wait = dt / 1000.0 * (total_dur_ms / 600.0)
            # ★ 靠近终点时额外减速（模拟精确对齐时的犹豫/微调）
            progress = pt["x"] / max_x if max_x > 0 else 1.0
            if progress > 0.85:
                wait *= 1.3
            wait = max(0.005, wait + random.uniform(-0.003, 0.003))
            await asyncio.sleep(wait)
            prev_t = pt["t"]

        # ★ 到达目标后小幅微调（模拟人类精确对准拼图）
        final_x = start_x + target_dist
        final_y = start_y + random.uniform(-0.3, 0.3)
        await page.mouse.move(final_x, final_y)
        await asyncio.sleep(random.uniform(0.04, 0.08))

        await asyncio.sleep(random.uniform(0.05, 0.12))
        await page.mouse.up()

    # ── 验证码通过判断（拼图专用）────────────────────────────────────

    async def _check_puzzle_passed(
        self, page,
        captcha_bounds: Optional[Dict] = None,
    ) -> bool:
        """
        判断拼图验证码是否通过。

        策略（从强到弱）:
          1. 成功文字出现（"验证成功"/"验证通过"/"success" 等）
          2. 验证码区域消失或被隐藏
          3. 区域内滑动特征消失（拼图/滑块元素不再可见）
          4. 页面 URL 发生变化（成功后跳转）
          5. 保守返回 False（不误判）
        """
        import asyncio
        await asyncio.sleep(0.5)

        url_before = page.url

        # 方法1: 成功提示文字（高置信度）
        for text in ["验证成功", "验证通过", "success", "passed", "完成验证"]:
            try:
                loc = page.locator(f"text={text}").first
                if await loc.is_visible(timeout=300):
                    print(f"  ✔ [check] 成功文字: {text}")
                    return True
            except Exception:
                pass

        # 方法1.5: 检查是否有绿色对勾/成功图标出现
        try:
            success_icon = await page.evaluate("""() => {
                const sels = [
                    '.success-icon', '.verify-success', '[class*="success"]',
                    '.icon-check', '.icon-success', '.verified'
                ];
                for (const sel of sels) {
                    const el = document.querySelector(sel);
                    if (el) {
                        const s = window.getComputedStyle(el);
                        if (s.display !== 'none' && s.visibility !== 'hidden') return true;
                    }
                }
                return false;
            }""")
            if success_icon:
                print("  ✔ [check] 成功图标出现")
                return True
        except Exception:
            pass

        # 方法2: 验证码容器被隐藏/移除
        if captcha_bounds:
            container_gone = await page.evaluate("""(bounds) => {
                const {x,y,width:w,height:h} = bounds;
                // 验证码区域是否还有可见的拼图/滑块元素
                let puzzleElementCount = 0;
                for (const el of document.querySelectorAll('canvas,img')) {
                    const r = el.getBoundingClientRect();
                    const s = window.getComputedStyle(el);
                    if (s.display==='none'||s.visibility==='hidden'||s.opacity==='0') continue;
                    const cx=r.left+r.width/2, cy=r.top+r.height/2;
                    if (cx>=x-10&&cx<=x+w+10&&cy>=y-10&&cy<=y+h+10
                        &&r.width>15&&r.height>15) {
                        puzzleElementCount++;
                    }
                }
                // 如果拼图区域内的 canvas/img 全部消失 → 验证已通过
                return puzzleElementCount === 0;
            }""", captcha_bounds)

            if container_gone:
                print("  ✔ [check] 拼图元素全部消失，判定通过")
                return True

        # 方法3: 区域内滑动特征消失
        if captcha_bounds:
            still_active = await page.evaluate("""(bounds) => {
                const {x,y,width:w,height:h} = bounds;
                for (const el of document.querySelectorAll('*')) {
                    const r = el.getBoundingClientRect();
                    const s = window.getComputedStyle(el);
                    if (s.display==='none'||s.visibility==='hidden') continue;
                    const cx=r.left+r.width/2, cy=r.top+r.height/2;
                    if (cx<x-10||cx>x+w+10||cy<y-10||cy>y+h+10) continue;
                    const cls=(typeof el.className==='string'?el.className:'').toLowerCase();
                    if (/slide[_-]?verify|verify[_-]?slide|slider[_-]?track|slide[_-]?bar|slider[_-]?mask/.test(cls)) return true;
                    const txt=(el.textContent||'').trim();
                    if (/向右滑动|拖动|slide|drag/i.test(txt)&&txt.length<30) return true;
                }
                return false;
            }""", captcha_bounds)

            if not still_active:
                print("  ✔ [check] 区域特征消失，判定通过")
                return True
            print("  ✗ [check] 滑块仍在，未通过")

        # 方法4: 页面URL变化
        await asyncio.sleep(0.3)
        if page.url != url_before:
            print(f"  ✔ [check] URL变化: {url_before[:50]} → {page.url[:50]}")
            return True

        return False

    # ── 自动检测验证码容器区域 ────────────────────────────────────────

    async def _auto_detect_captcha_bounds(self, page) -> Optional[Dict]:
        """
        ★ 新增: 当没有 slider_ref 时，自动扫描页面找到验证码容器。
        通过查找包含 canvas/img + 滑块按钮的容器区域。
        """
        try:
            bounds = await page.evaluate("""() => {
                // 常见验证码容器选择器
                const containerSels = [
                    '.slide-verify', '.slide-verify-wrap', '.captcha-container',
                    '.verify-wrap', '.slider-verify', '[class*="slide-verify"]',
                    '[class*="captcha-wrap"]', '[class*="verify-container"]',
                    '[class*="slider-container"]', '[class*="puzzle-captcha"]',
                    '[class*="jigsaw"]',
                ];
                for (const sel of containerSels) {
                    const el = document.querySelector(sel);
                    if (!el) continue;
                    const r = el.getBoundingClientRect();
                    const s = window.getComputedStyle(el);
                    if (s.display==='none'||s.visibility==='hidden') continue;
                    if (r.width > 100 && r.height > 80) {
                        return {x:r.left,y:r.top,width:r.width,height:r.height};
                    }
                }

                // 兜底: 找包含 canvas 和类似 slider 元素的最小公共容器
                const canvases = [...document.querySelectorAll('canvas')].filter(el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 100 && r.height > 50;
                });
                if (canvases.length >= 1) {
                    // 找 canvas 的父容器中包含滑块按钮的那个
                    let container = canvases[0].parentElement;
                    for (let i = 0; i < 5 && container; i++) {
                        const r = container.getBoundingClientRect();
                        if (r.height > 100 && r.height < 600) {
                            // 检查这个容器内是否有拖拽按钮
                            const hasSlider = container.querySelector(
                                '[class*="slider"],[class*="drag"],[class*="handler"],[class*="move-btn"]'
                            );
                            if (hasSlider || r.height > r.width * 0.5) {
                                return {x:r.left,y:r.top,width:r.width,height:r.height};
                            }
                        }
                        container = container.parentElement;
                    }
                    // 用 canvas 本身 + 下方空间估算
                    const cr = canvases[0].getBoundingClientRect();
                    return {x:cr.left-5,y:cr.top-5,width:cr.width+10,height:cr.height+60};
                }
                return null;
            }""")
            return bounds
        except Exception:
            return None

    # ── 辅助工具 ────────────────────────────────────────────────────────

    async def _find_handle_in_captcha(self, page, captcha_bounds: dict) -> Optional[dict]:
        """
        在验证码区域内找到拖拽按钮（小箭头/拼图图标），返回其中心坐标。
        滑块按钮特征：尺寸小（10-75px）、在区域下半部分、横向靠左、有 cursor:pointer。
        """
        return await page.evaluate("""(bounds) => {
            const {x:bx,y:by,width:bw,height:bh} = bounds;
            let best=null, bestScore=-1;
            for (const el of document.querySelectorAll('div,span,button,i,a,svg')) {
                const r = el.getBoundingClientRect();
                const s = window.getComputedStyle(el);
                if (s.display==='none'||s.visibility==='hidden') continue;
                if (r.left<bx-5||r.top<by-5||r.right>bx+bw+5||r.bottom>by+bh+5) continue;
                if (r.width<10||r.width>75||r.height<10||r.height>75) continue;
                const relTop  = (r.top  - by) / bh;
                const relLeft = (r.left - bx) / bw;
                if (relTop < 0.55 || relLeft > 0.45) continue;
                let score = (0.45-relLeft)*60 + relTop*30;
                const cls=(typeof el.className==='string'?el.className:'').toLowerCase();
                if (/slide|drag|move|handler|arrow|btn|handle|mask|puzzle/.test(cls)) score+=50;
                if (s.cursor==='pointer'||s.cursor==='grab') score+=25;
                const bg=s.backgroundColor;
                if (bg&&bg!=='rgba(0, 0, 0, 0)'&&bg!=='transparent') score+=10;
                if (score>bestScore){bestScore=score;
                    best={cx:r.left+r.width/2,cy:r.top+r.height/2,
                          w:r.width,h:r.height,score:score,cls:cls};}
            }
            if (best&&best.score>5) return best;
            // 估算值 fallback
            return {cx:bx+22,cy:by+bh*0.87,w:40,h:40,score:0,cls:"estimated"};
        }""", captcha_bounds)

    async def _auto_detect_slider_selector(self, page) -> Optional[str]:
        """按优先级尝试常见滑块选择器，使用非阻塞 is_visible()"""
        candidates = [
            ".slider-move-btn", ".sliderMoveBtn", ".slide-btn",
            ".tc-slider-normal", "#tcaptcha_drag_thumb",
            ".yidun_slider", ".yidun_jigsaw",
            "[class*='slider-btn']", "[class*='slider-handle']",
            "[class*='drag-btn']", "[class*='drag_btn']",
            "[class*='slide-btn']", "[class*='verify-move-block']",
            "[class*='verify-drag']", "[class*='move-btn']",
            "[class*='puzzle']", "[class*='jigsaw']",
            "[role='slider']", "div.handler", "div[class*='handler']",
        ]
        for sel in candidates:
            try:
                loc = page.locator(sel)
                if await loc.count() > 0 and await loc.first.is_visible():
                    return sel
            except Exception:
                pass
        return None

    async def _js_scan_slider(self, page) -> Optional[str]:
        """JS 全局扫描兜底"""
        result = await page.evaluate(r"""() => {
            const cands = [...document.querySelectorAll('div,span,button,i,a')].filter(el=>{
                const s=window.getComputedStyle(el);
                if(s.display==='none'||s.visibility==='hidden') return false;
                const r=el.getBoundingClientRect();
                if(r.width<15||r.width>100||r.height<15||r.height>80) return false;
                if(r.top<0||r.left<0) return false;
                const cls=(typeof el.className==='string'?el.className:'').toLowerCase();
                return /slide|drag|move|slider|handler|arrow|verify|puzzle/.test(cls)||s.cursor==='pointer';
            });
            if(!cands.length) return null;
            cands.sort((a,b)=>b.getBoundingClientRect().top-a.getBoundingClientRect().top);
            const el=cands[0];
            if(el.id) return '#'+el.id;
            if(el.className&&typeof el.className==='string'){
                const c=el.className.trim().split(/\s+/)[0];
                if(c) return '.'+c;
            }
            return null;
        }""")
        if result:
            print(f"  🔍 [JS扫描] 找到滑块: {result}")
        return result

    async def _try_refresh_captcha(self, page):
        """点击验证码刷新按钮。"""
        try:
            await page.evaluate("""() => {
                const sels = [
                    '.btn-refresh',
                    '.captcha-refresh',
                    '.refresh-btn',
                    '[class*="refresh"]',
                    '[title*="刷新"]',
                    '[title*="换一张"]',
                    'svg.icon-refresh',
                    'i.icon-refresh',
                    '[aria-label="refresh"]'
                ];
                for (const sel of sels) {
                    try {
                        const el = document.querySelector(sel);
                        if (!el) continue;
                        const s = window.getComputedStyle(el);
                        if (s.display !== 'none' && s.visibility !== 'hidden') {
                            el.click();
                            return true;
                        }
                    } catch (ignore) {}
                }
                return false;
            }""")
        except Exception as e:
            print(f"  ⚠️ [_try_refresh_captcha] 失败: {e}")

        # ==================== 关闭浏览器 ====================

    async def close(self):
        try:
            for p in self._pages.values():
                if not p.is_closed():
                    await p.close()
            if self.context:
                await self.context.close()
            if self.browser:
                await self.browser.close()
            if self.playwright:
                await self.playwright.stop()
        except Exception:
            pass
        finally:
            self._launched = False
            self._pages.clear()
            self._active_tab_id = None
            self.context = None
            self.browser = None
            self.playwright = None
            self._ref_map.clear()
            self._new_pages_since_last_action.clear()