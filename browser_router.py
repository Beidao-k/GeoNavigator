import os
import hashlib
import json
from urllib.parse import urlparse
from typing import Dict, Any, Optional
from browser_manager import BrowserManager


class BrowserToolRouter:
    """将统一 browser tool 的 action 路由到 BrowserManager
    ★ v8.0: 文本 SOP 注入 + UI 动作流记录 (供文本SOP提炼引擎)
    """

    def __init__(self, browser: BrowserManager, memory_manager=None,
                 get_task_dir=None, record_file=None, short_memory=None,
                 sop_enabled_fn=None):
        self.browser = browser
        self.memory = memory_manager
        self._sop_enabled_fn = sop_enabled_fn
        self._get_task_dir = get_task_dir
        self._record_file = record_file
        self.short_memory = short_memory

        # ★ v4.4: SOP 目录基于脚本文件位置，而非 cwd
        self._script_dir = os.path.dirname(os.path.abspath(__file__))

        # ★ 自动截图开关 (默认关闭)
        self.auto_screenshot_enabled: bool = False
        self._screenshot_counter: int = 0

        # ★★★ v8.0: SOP 匹配状态追踪 (供提炼引擎判断是否需要生成/更新文本SOP) ★★★
        self._sop_matched: bool = False              # 本次会话中是否匹配到了文本 SOP
        self._sop_target_url: str = ""               # 首次 navigate 的目标 URL (用于提炼时确定 url_pattern)
        self._sop_match_reason: str = ""             # "matched" / "no_sop_found"
        self._matched_sop_key: str = ""
        self._navigate_timestamp: str = ""           # navigate 时间戳 (用于导出 action trace)
        self._last_context_injection_key: str = ""
        self._last_context_injection_signature: str = ""

    def _is_sop_enabled(self) -> bool:
        if self._sop_enabled_fn:
            return self._sop_enabled_fn()
        return True

    @staticmethod
    def _site_injection_key(url: str) -> str:
        try:
            host = urlparse(url).netloc or url
            if host.startswith("www."):
                host = host[4:]
            return host.replace(".", "_").replace(":", "_") or "unknown_site"
        except Exception:
            return "unknown_site"

    def _get_sop_for_url(self, url: str) -> str:
        """根据 URL 域名查找匹配的 SOP 提示词文件
        ★ v4.4 修复:
          1. 受 sop_enabled 模块开关控制
          2. 使用 __file__ 目录而非 os.getcwd()
          3. 同时搜索 cwd 和 script_dir 两个位置
        """
        if not self._is_sop_enabled():
            return ""

        try:
            domain = urlparse(url).netloc
            if domain.startswith("www."):
                domain = domain[4:]

            parts = domain.split('.')
            possible_names = [domain]
            if len(parts) > 2:
                possible_names.append('.'.join(parts[-2:]))

            # ★ v4.4 修复: 搜索多个可能的 sops 目录
            sop_dirs = [
                os.path.join(self._script_dir, "sops"),       # 脚本同级
                os.path.join(os.getcwd(), "sops"),             # 当前工作目录
                os.path.join(self._script_dir, "..", "sops"),  # 上级目录
            ]

            for sop_dir in sop_dirs:
                if not os.path.exists(sop_dir):
                    continue

                for name in possible_names:
                    sop_file = os.path.join(sop_dir, f"{name}.md")
                    if os.path.exists(sop_file):
                        with open(sop_file, 'r', encoding='utf-8') as f:
                            content = f.read()
                        print(f"📖 [SOP] 已加载: {sop_file}")
                        return content

            # 如果所有目录都没找到，确保至少一个目录存在
            primary_sop_dir = os.path.join(self._script_dir, "sops")
            if not os.path.exists(primary_sop_dir):
                os.makedirs(primary_sop_dir, exist_ok=True)

            return ""
        except Exception as e:
            print(f"⚠️ [SOP Loader] 读取 SOP 失败: {e}")
            return ""

    def _try_recall_credentials_for_url(self, url: str) -> Dict[str, Any]:
        """★ v4.4 新增: 统一的凭证查找方法，可在 navigate 和 snapshot 时复用"""
        if not self.memory:
            return {"found": False, "message": "记忆系统未启用"}

        cred_check = self.memory.auto_recall_for_url(url)
        if cred_check.get("found"):
            creds = cred_check["credentials"]
            cred_lines = []
            for c in creds:
                try:
                    parsed = json.loads(c["value"])
                    detail = ", ".join(f"{k}={v}" for k, v in parsed.items())
                except Exception:
                    detail = c["value"]
                cred_lines.append(f"  {c['key']}: {detail}")
            return {
                "found": True,
                "credentials": creds,
                "hint": (
                    f"🔑 找到 {len(creds)} 条相关凭证:\n"
                    + "\n".join(cred_lines)
                ),
            }
        return {"found": False, "message": f"未找到与 {urlparse(url).netloc} 相关的凭证"}

    async def execute(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """路由 browser tool 调用到具体方法"""
        action = arguments.get("action", "")

        if self._get_task_dir:
            task_dir = self._get_task_dir()
            self.browser.set_download_dir(str(task_dir))

        router = {
            "navigate": self._navigate,
            "snapshot": self._snapshot,
            "act": self._act,
            "screenshot": self._screenshot,
            "get_content": self._get_content,
            "scroll": self._scroll,
            "wait": self._wait,
            "click_download": self._click_download,
            "evaluate": self._evaluate,
            "tabs": self._tabs,
            "focus_tab": self._focus_tab,
            "close_tab": self._close_tab,
            "back": self._back,
            "forward": self._forward,
            "reload": self._reload,
            "upload": self._upload,
            "pdf": self._pdf,
            "dialog": self._dialog,
            "close": self._close,
            "slide_captcha": self._slide_captcha,
        }

        handler = router.get(action)
        if not handler:
            return {
                "success": False,
                "error": f"未知 browser action: {action}",
                "available_actions": list(router.keys()),
            }

        result = await handler(arguments)

        # 记录页面访问到短期记忆
        if self.short_memory and action in ("navigate", "act") and result.get("success"):
            url = result.get("url", "")
            if url:
                self.short_memory.add("page_visit", {"url": url, "action": action})

        # ★★★ v4.4 修复: navigate 时注入 SOP + 凭证 ★★★
        if action == "navigate" and result.get("success"):
            url = result.get("url", "")
            self._inject_sop_and_credentials(result, url)

        # 记录下载
        if result.get("downloads") and self._record_file:
            for dl in result["downloads"]:
                if dl.get("status") == "completed":
                    self._record_file(
                        dl.get("filename", ""), dl.get("url", ""),
                        dl.get("size", 0), "",
                    )

        # ★ 自动截图：每次浏览器动作成功后保存截图
        if (self.auto_screenshot_enabled
                and result.get("success")
                and action in ("navigate", "act", "click_download",
                               "scroll", "slide_captcha", "reload",
                               "back", "forward")
                and self.browser.page
                and not self.browser.page.is_closed()):
            try:
                await self._auto_save_screenshot(action)
            except Exception as _e:
                print(f"  ⚠️ [AutoShot] 截图失败: {_e}")

        return result

    def _inject_sop_and_credentials(self, result: Dict, url: str):
        """Inject SOP/credential context once per site/signature.

        Repeated navigate/snapshot calls on the same site only receive a short
        marker, preventing the full SOP and credentials from being copied into
        every browser round.
        """
        if not url:
            return

        site_key = self._site_injection_key(url)
        cred_result = self._try_recall_credentials_for_url(url)

        sop_parts = []
        hints = []

        expert_sop = self._get_sop_for_url(url)
        if expert_sop:
            sop_parts.append(f"[Expert SOP]\n{expert_sop}")
            hints.append("Expert SOP is available and should be followed first")

        if self._is_sop_enabled() and self.memory:
            sop_data = self.memory.get_sop_for_url(url)
            if sop_data:
                guide_text = sop_data.get("guide_text", "")
                intent = sop_data.get("intent", "")
                if guide_text:
                    sop_parts.append(f"[Distilled SOP - {intent}]\n{guide_text}")
                    hints.append(f"Distilled SOP is available for this site ({intent})")

        signature = json.dumps({
            "site": site_key,
            "sop": sop_parts,
            "credentials": [
                {
                    "key": c.get("key", ""),
                    "value_hash": hashlib.sha256(
                        str(c.get("value", "")).encode("utf-8")
                    ).hexdigest(),
                }
                for c in cred_result.get("credentials", [])
            ] if cred_result.get("found") else [],
        }, ensure_ascii=False, sort_keys=True)
        already_injected = (
            self._last_context_injection_key == site_key
            and self._last_context_injection_signature == signature
        )

        if already_injected:
            if sop_parts:
                result["site_operation_guide"] = f"SOP already injected: {site_key}"
            if cred_result.get("found"):
                result["credentials_hint"] = f"Credentials already injected: {site_key}"
            return

        self._last_context_injection_key = site_key
        self._last_context_injection_signature = signature

        if cred_result.get("found"):
            result["stored_credentials_found"] = True
            result["credentials_hint"] = cred_result["hint"]
            result["credentials"] = cred_result["credentials"]

        if sop_parts:
            conflict_policy = (
                "[Experience Conflict Policy]\n"
                "Treat the current Spatial-Aware DOM/snapshot as the ground truth. "
                "Expert experience has priority over distilled experience, but both "
                "must be checked against the live page. If an experience step conflicts "
                "with the current DOM, re-snapshot, replan, and follow the live interface "
                "instead of forcing the historical procedure."
            )
            result["site_operation_guide"] = "\n\n---\n\n".join(
                [conflict_policy] + sop_parts
            )
            result["_hint"] = "; ".join(hints) + "."

    # ==================== Action 处理器 ====================

    async def _navigate(self, args: Dict) -> Dict:
        from datetime import datetime as _dt

        # ★ BUG FIX (v8.1): 只在首次 navigate 时记录时间戳和目标 URL。
        # 原实现每次 navigate 都覆盖 _navigate_timestamp / _sop_target_url，
        # 导致提炼引擎用"最后一次跳转"的时间戳过滤 action trace，
        # 把登录、搜索等前期操作全部截断，最终只能提炼到末段（如下载页）的操作。
        is_first_navigate = not self._navigate_timestamp
        if is_first_navigate:
            self._navigate_timestamp = _dt.now().isoformat()

        result = await self.browser.navigate(
            url=args.get("url", ""),
            wait_until=args.get("wait_until", "domcontentloaded"),
            timeout=args.get("timeout", 60000),
            new_tab=args.get("new_tab", False),
        )

        # ★ v8.0: 记录 SOP 匹配状态 (供任务结束时提炼引擎判断是否需要生成新 SOP)
        # 注: SOP 的实际注入由 execute() 调用 _inject_sop_and_credentials() 统一处理
        # ★ BUG FIX (v8.1): _sop_target_url 同样只在首次 navigate 时设置，
        # 防止后续页面跳转把 url_pattern 改为下载页 URL 而非任务起始页。
        # _sop_matched 也只在首次导航时确定：首次进入的网站决定了本次任务有无历史 SOP。
        if (result.get("success")
                and self.memory
                and self.browser.page
                and not self.browser.page.is_closed()):
            url = result.get("url", "") or self.browser.page.url
            if is_first_navigate:
                sop_data = self.memory.get_sop_for_url(url)
                if sop_data and sop_data.get("guide_text"):
                    self._sop_matched = True
                    self._sop_match_reason = "matched"
                    self._matched_sop_key = sop_data.get("memory_key", "")
                else:
                    self._sop_matched = False
                    self._sop_match_reason = "no_sop_found"
                    self._matched_sop_key = ""
                self._sop_target_url = url
            # 后续 navigate 不再覆盖以上三个状态字段

        return result

    async def _snapshot(self, args: Dict) -> Dict:
        # ★ v7.1: 支持 focus_selector 聚焦扫描
        focus_selector = args.get("focus_selector")
        result = await self.browser.snapshot(
            compact=True,
            focus_selector=focus_selector,
        )

        if not result.get("success") or not self.browser.page:
            return result

        url = self.browser.page.url

        # ★★★ v4.4 关键修复: snapshot 时也注入 SOP 和凭证 ★★★
        self._inject_sop_and_credentials(result, url)

        # ★★★ 登录表单检测 + 凭证明文展示 (凭证永远可用) ★★★
        if result.get("login_form_detected"):
            if self.memory:
                cred_check = self.memory.auto_recall_for_url(url)
                if cred_check.get("found"):
                    creds = cred_check["credentials"]
                    cred_lines = []
                    for c in creds:
                        try:
                            parsed = json.loads(c["value"])
                            detail = ", ".join(f"{k}={v}" for k, v in parsed.items())
                        except Exception:
                            detail = c["value"]
                        cred_lines.append(f"  {c['key']}: {detail}")
                    result["login_hint"] = (
                        f"🔑 检测到登录表单！凭证明文如下:\n"
                        + "\n".join(cred_lines)
                        + "\n💡 请使用以上凭证自动填写登录表单。"
                    )
                else:
                    result["login_hint"] = (
                        "🔑 检测到登录表单，但未找到存储的凭证。"
                        "\n💡 如果用户提供了账号密码，请先用 memory_store 存储后再登录。"
                    )

        return result

    async def _act(self, args: Dict) -> Dict:
        ref = args.get("ref", "")
        action_type = args.get("action_type", "click")

        if not ref:
            return {
                "success": False,
                "error": "act 需要 ref 参数。请先调用 snapshot 获取元素 ref。",
            }

        # ★ v8.0: 记录操作前的元素信息和 URL (供文本SOP提炼引擎)
        url_before = self.browser.page.url if self.browser.page and not self.browser.page.is_closed() else ""
        element_info = self.browser._ref_map.get(ref, {})

        result = await self.browser.act(
            ref=ref,
            action_type=action_type,
            text=args.get("text", ""),
            key=args.get("key", ""),
            to_ref=args.get("to_ref", ""),
            option=args.get("option", ""),
            timeout=args.get("timeout", 10000),
        )

        url_after = self.browser.page.url if self.browser.page and not self.browser.page.is_closed() else ""

        # ★★★ v8.0: 记录详细的 UI 动作到短期记忆 (文本SOP提炼引擎核心数据源) ★★★
        if self.short_memory and result.get("success"):
            self.short_memory.add("browser_action", {
                "ref": ref,
                "action_type": action_type,
                "element_name": element_info.get("name", ""),
                "element_role": element_info.get("role", ""),
                "text": args.get("text", ""),
                "key": args.get("key", ""),
                "url_before": url_before,
                "url_after": url_after,
            })

        downloads = self.browser.consume_downloads()
        if downloads:
            result["downloads"] = downloads
            if self._record_file and self.short_memory:
                for dl in downloads:
                    if dl.get("status") == "completed":
                        self._record_file(
                            dl.get("filename", ""), dl.get("url", ""),
                            dl.get("size", 0), "",
                        )
                        self.short_memory.add("download", {
                            "filename": dl.get("filename", ""),
                            "url": dl.get("url", ""),
                            "size_mb": dl.get("size_mb", 0),
                            "method": "browser_native",
                        })

        return result

    async def _screenshot(self, args: Dict) -> Dict:
        return await self.browser.screenshot(
            filename=args.get("filename"),
            full_page=args.get("full_page", False),
            ref=args.get("ref"),
        )

    async def _get_content(self, args: Dict) -> Dict:
        return await self.browser.get_content(
            selector=args.get("selector"),
            content_type=args.get("content_type", "text"),
        )

    async def _scroll(self, args: Dict) -> Dict:
        return await self.browser.scroll(
            direction=args.get("direction", "down"),
            pixels=args.get("pixels", 500),
            ref=args.get("ref"),
        )

    async def _wait(self, args: Dict) -> Dict:
        return await self.browser.wait(
            selector=args.get("selector"),
            text=args.get("wait_text"),
            url_pattern=args.get("url_pattern"),
            load_state=args.get("load_state"),
            js_fn=args.get("js_fn"),
            timeout=args.get("timeout", 30000),
        )

    async def _click_download(self, args: Dict) -> Dict:
        ref = args.get("ref", "")
        if not ref:
            return {"success": False, "error": "click_download 需要 ref"}

        save_dir = str(self._get_task_dir()) if self._get_task_dir else None
        result = await self.browser.click_and_download(
            ref=ref, save_dir=save_dir,
            timeout=args.get("timeout", 60000),
        )

        if result.get("success") and self._record_file:
            self._record_file(
                result.get("filename", ""), result.get("download_url", ""),
                result.get("size", 0), "",
            )
        if result.get("success") and self.short_memory:
            self.short_memory.add("download", {
                "filename": result.get("filename", ""),
                "url": result.get("download_url", ""),
                "size_mb": result.get("size_mb", 0),
                "method": "click_download",
            })

        return result

    async def _evaluate(self, args: Dict) -> Dict:
        return await self.browser.evaluate(
            expression=args.get("expression", ""),
            wait_after=args.get("timeout", 0),
        )

    async def _tabs(self, _args: Dict) -> Dict:
        return await self.browser.list_tabs()

    async def _focus_tab(self, args: Dict) -> Dict:
        return await self.browser.focus_tab(args.get("tab_id", ""))

    async def _close_tab(self, args: Dict) -> Dict:
        return await self.browser.close_tab(args.get("tab_id"))

    async def _back(self, _args: Dict) -> Dict:
        return await self.browser.go_back()

    async def _forward(self, _args: Dict) -> Dict:
        return await self.browser.go_forward()

    async def _reload(self, _args: Dict) -> Dict:
        return await self.browser.reload()

    async def _upload(self, args: Dict) -> Dict:
        return await self.browser.upload(
            ref=args.get("ref", ""),
            files=args.get("files", []),
        )

    async def _pdf(self, args: Dict) -> Dict:
        return await self.browser.pdf(filename=args.get("filename"))

    async def _dialog(self, args: Dict) -> Dict:
        return await self.browser.arm_dialog(
            action=args.get("dialog_action", "accept"),
            text=args.get("dialog_text", ""),
        )

    async def _close(self, _args: Dict) -> Dict:
        await self.browser.close()
        return {"success": True, "message": "浏览器已关闭"}

    async def _auto_save_screenshot(self, action: str):
        """每次动作后自动截图，保存到 <task_dir>/screenshots/"""
        from datetime import datetime as _dt
        import os as _os

        page = self.browser.page
        if not page or page.is_closed():
            return

        if self._get_task_dir:
            base_dir = str(self._get_task_dir())
        else:
            base_dir = str(self.browser.download_dir)

        screenshot_dir = _os.path.join(base_dir, "screenshots")
        _os.makedirs(screenshot_dir, exist_ok=True)

        self._screenshot_counter += 1
        ts = _dt.now().strftime("%H%M%S")
        filename = f"{self._screenshot_counter:04d}_{action}_{ts}.png"
        save_path = _os.path.join(screenshot_dir, filename)

        await page.screenshot(path=save_path, full_page=False)
        print(f"  📸 [AutoShot] {filename}  →  {save_path}")

    async def _slide_captcha(self, args: Dict) -> Dict:
        """
        路由 slide_captcha action 到 BrowserManager.slide_captcha()
        ★ 专门处理滑块拼图验证码 (Jigsaw Puzzle CAPTCHA)

        LLM 可传入的参数:
          slider_ref       snapshot 返回的验证码区域 ref（优先，如 "e1"）
          slider_selector  滑块按钮 CSS 选择器（可选，不传则自动探测）
          bg_selector      拼图背景图 CSS 选择器（可选，系统自动检测）
          piece_selector   拼图块 CSS 选择器（可选，系统自动检测）
          drag_distance    手动指定拖拽像素数（可选，系统自动识别缺口位置）
          max_retries      最大重试次数，默认 3
          timeout          超时毫秒
        """
        result = await self.browser.slide_captcha(
            slider_ref=args.get("slider_ref"),
            slider_selector=args.get("slider_selector"),
            bg_selector=args.get("bg_selector"),
            piece_selector=args.get("piece_selector"),
            drag_distance=args.get("drag_distance"),
            max_retries=args.get("max_retries", 3),
            timeout=args.get("timeout", 15000),
        )
        # 注: slide_captcha 内部已集成拼图缺口识别 (ddddocr/OpenCV) + _find_handle_in_captcha
        # slider_ref 传验证码整体区域 ref 即可，系统自动定位 bg/piece/handle 并计算精确拖拽距离

        # 记录到短期记忆，供文本SOP提炼引擎学习
        if self.short_memory and result.get("success"):
            url = self.browser.page.url if self.browser.page else ""
            self.short_memory.add("browser_action", {
                "action_type": "slide_captcha",
                "url_before": url,
                "url_after": url,
                "element_name": "slider_captcha",
                "element_role": "slider",
                "drag_distance": result.get("distance", 0),
                "method": result.get("method", "unknown"),
            })

        return result