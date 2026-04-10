import re
import asyncio
from typing import Dict, Any, List, Optional


class SkillExecutionError(Exception):
    """技能序列执行失败"""

    def __init__(self, step_index: int, action: str, reason: str):
        self.step_index = step_index
        self.action = action
        self.reason = reason
        super().__init__(
            f"步骤 {step_index} 失败 (action={action}): {reason}"
        )


class ActionRunner:
    """
    纯 Playwright 技能序列执行器。

    用法:
        runner = ActionRunner(page)
        await runner.execute_skill_sequence(
            sequence=[...],
            variables={"USERNAME": "user@example.com", "PASSWORD": "xxx"}
        )
    """

    # 每步默认超时 (毫秒)
    DEFAULT_STEP_TIMEOUT_MS = 5000

    def __init__(self, page):
        """
        Args:
            page: Playwright Page 对象 (已经导航到目标页面)
        """
        self.page = page
        self.executed_steps: List[Dict[str, Any]] = []

    # ==================== 公共接口 ====================

    async def execute_skill_sequence(
        self,
        sequence: List[Dict[str, Any]],
        variables: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """
        依次执行 skill_sequence JSON 数组中的每一步。

        Args:
            sequence: 技能序列列表, 每项包含 action / target / value 等字段
            variables: 变量字典, 用于替换占位符 {USERNAME}, {PASSWORD} 等

        Returns:
            {"success": True, "steps_executed": N, "final_url": "..."}

        Raises:
            SkillExecutionError: 任意步骤失败时抛出，包含失败步骤索引和原因
        """
        variables = variables or {}
        self.executed_steps = []

        for idx, step in enumerate(sequence):
            action = step.get("action", "")
            try:
                await self._execute_step(idx, step, variables)
                self.executed_steps.append({
                    "step": idx,
                    "action": action,
                    "status": "success",
                })
                print(f"  ✅ [ActionRunner] 步骤 {idx}: {action} — 成功")
            except SkillExecutionError:
                # 直接向上抛出，由调用方处理降级
                raise
            except Exception as e:
                raise SkillExecutionError(
                    step_index=idx, action=action,
                    reason=f"未预期异常: {str(e)}"
                )

        final_url = self.page.url if not self.page.is_closed() else "(页面已关闭)"
        return {
            "success": True,
            "steps_executed": len(self.executed_steps),
            "final_url": final_url,
        }

    # ==================== 步骤分发 ====================

    async def _execute_step(
        self,
        idx: int,
        step: Dict[str, Any],
        variables: Dict[str, str],
    ):
        """分发单步执行"""
        action = step.get("action", "").lower().strip()
        target = step.get("target", {})
        raw_value = step.get("value", "")
        value = self._resolve_variables(str(raw_value), variables) if raw_value else ""
        timeout_ms = step.get("timeout_ms", self.DEFAULT_STEP_TIMEOUT_MS)

        dispatch = {
            "fill":          self._do_fill,
            "click":         self._do_click,
            "press":         self._do_press,
            "select":        self._do_select,
            "check":         self._do_check,
            "uncheck":       self._do_uncheck,
            "hover":         self._do_hover,
            "scroll":        self._do_scroll,
            "wait_for":      self._do_wait_for,
            "wait":          self._do_wait_for,       # alias
            "navigate":      self._do_navigate,
            "evaluate":      self._do_evaluate,
            "slide_captcha": self._do_slide_captcha,
        }

        handler = dispatch.get(action)
        if not handler:
            raise SkillExecutionError(
                step_index=idx, action=action,
                reason=f"不支持的动作类型: {action}"
            )

        try:
            await handler(idx, target, value, timeout_ms)
        except SkillExecutionError:
            raise
        except Exception as e:
            error_msg = str(e)
            # Playwright 超时错误的特征文本
            if "timeout" in error_msg.lower() or "Timeout" in error_msg:
                raise SkillExecutionError(
                    step_index=idx, action=action,
                    reason=f"操作超时 ({timeout_ms}ms): 元素未找到或不可交互"
                )
            raise SkillExecutionError(
                step_index=idx, action=action,
                reason=error_msg
            )

    # ==================== 动作实现 ====================

    async def _do_fill(self, idx, target, value, timeout_ms):
        locator = self._build_locator(target)
        await locator.fill(value, timeout=timeout_ms)

    async def _do_click(self, idx, target, value, timeout_ms):
        locator = self._build_locator(target)
        await locator.click(timeout=timeout_ms)

    async def _do_press(self, idx, target, value, timeout_ms):
        key = value or target.get("key", "Enter")
        if target.get("role") or target.get("selector"):
            locator = self._build_locator(target)
            await locator.press(key, timeout=timeout_ms)
        else:
            # 无 target 时直接在页面上按键
            await self.page.keyboard.press(key)

    async def _do_select(self, idx, target, value, timeout_ms):
        locator = self._build_locator(target)
        await locator.select_option(value, timeout=timeout_ms)

    async def _do_check(self, idx, target, value, timeout_ms):
        locator = self._build_locator(target)
        await locator.check(timeout=timeout_ms)

    async def _do_uncheck(self, idx, target, value, timeout_ms):
        locator = self._build_locator(target)
        await locator.uncheck(timeout=timeout_ms)

    async def _do_hover(self, idx, target, value, timeout_ms):
        locator = self._build_locator(target)
        await locator.hover(timeout=timeout_ms)

    async def _do_scroll(self, idx, target, value, timeout_ms):
        direction = target.get("direction", "down")
        pixels = int(value) if value and value.isdigit() else 500
        delta = pixels if direction == "down" else -pixels
        await self.page.mouse.wheel(0, delta)
        await asyncio.sleep(0.3)

    async def _do_wait_for(self, idx, target, value, timeout_ms):
        """等待特定状态"""
        state = target.get("state", "") if isinstance(target, dict) else str(target)
        if not state:
            state = value or "networkidle"

        if state == "url_changes":
            old_url = self.page.url
            try:
                await self.page.wait_for_url(
                    re.compile(f"^(?!{re.escape(old_url)}$)"),
                    timeout=timeout_ms,
                )
            except Exception:
                # URL 未变化也不一定是错误，页面可能已通过 AJAX 更新
                pass
        elif state == "networkidle":
            try:
                await self.page.wait_for_load_state("networkidle", timeout=timeout_ms)
            except Exception:
                pass
        elif state == "load":
            await self.page.wait_for_load_state("load", timeout=timeout_ms)
        elif state == "domcontentloaded":
            await self.page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        elif state.startswith("selector:"):
            selector = state[len("selector:"):]
            await self.page.wait_for_selector(selector, timeout=timeout_ms)
        elif state.startswith("text:"):
            text = state[len("text:"):]
            await self.page.wait_for_selector(f"text={text}", timeout=timeout_ms)
        elif state.startswith("url:"):
            url_pattern = state[len("url:"):]
            await self.page.wait_for_url(re.compile(url_pattern), timeout=timeout_ms)
        else:
            # 默认等一小段时间
            await asyncio.sleep(min(timeout_ms / 1000, 2))

    async def _do_navigate(self, idx, target, value, timeout_ms):
        url = value or target.get("url", "")
        if not url:
            raise SkillExecutionError(idx, "navigate", "缺少目标 URL")
        await self.page.goto(url, timeout=timeout_ms, wait_until="load")

    async def _do_evaluate(self, idx, target, value, timeout_ms):
        expression = value or target.get("expression", "")
        if not expression:
            raise SkillExecutionError(idx, "evaluate", "缺少 JavaScript 表达式")
        await self.page.evaluate(expression)

    async def _do_slide_captcha(self, idx, target, value, timeout_ms):
        """
        SOP 序列中的滑块拼图验证码步骤 (Jigsaw Puzzle CAPTCHA)。

        ★ 专门处理拼图类型: 识别缺口位置，精确拖拽拼图块使其与缺口重合。

        SOP JSON 格式示例:
          {
            "action": "slide_captcha",
            "target": {
              "slider_selector": ".slider-move-btn",
              "max_retries": 3
            },
            "value": "150",       // 可选：手动指定拖拽距离(px)
            "timeout_ms": 15000
          }
        """
        import asyncio, math, random

        if not isinstance(target, dict):
            target = {}

        slider_selector = target.get("slider_selector") or None
        max_retries = int(target.get("max_retries", 3))
        drag_distance = None
        if value and str(value).isdigit():
            drag_distance = int(value)

        page = self.page

        # 自动探测滑块选择器
        if not slider_selector:
            candidates = [
                ".slider-move-btn", ".sliderMoveBtn", ".slide-btn",
                ".tc-slider-normal", "#tcaptcha_drag_thumb",
                ".yidun_slider", "[class*='slider-btn']",
                "[class*='drag-btn']", "[class*='verify-move-block']",
                "[class*='puzzle']", "[class*='jigsaw']",
            ]
            for sel in candidates:
                try:
                    el = page.locator(sel).first
                    if await el.is_visible():
                        slider_selector = sel
                        break
                except Exception:
                    pass

        if not slider_selector:
            raise SkillExecutionError(
                idx, "slide_captcha",
                "未找到滑块按钮，请在 SOP target 中指定 slider_selector"
            )

        def ease_in_out(t):
            return t * t * (3 - 2 * t)

        for attempt in range(max_retries):
            handle = page.locator(slider_selector).first
            box = await handle.bounding_box()
            if not box:
                raise SkillExecutionError(idx, "slide_captcha", "无法获取滑块边界框")

            cx = box["x"] + box["width"] / 2
            cy = box["y"] + box["height"] / 2

            # ★ 拼图模式: 尝试用视觉方法检测缺口距离
            if drag_distance:
                dist = float(drag_distance)
            else:
                dist = await self._detect_puzzle_gap_for_sop(page, cx)
                if dist <= 0:
                    # 降级到启发式
                    dist = float(random.randint(130, 220))

            await page.mouse.move(cx, cy)
            await asyncio.sleep(random.uniform(0.05, 0.12))
            await page.mouse.down()
            await asyncio.sleep(random.uniform(0.08, 0.15))

            steps = random.randint(28, 38)
            overshoot = random.uniform(4, 10)

            for step in range(steps + 1):
                t = step / steps
                if t < 0.9:
                    eased = ease_in_out(t / 0.9) * (dist + overshoot)
                else:
                    eased = (dist + overshoot) - ease_in_out((t - 0.9) / 0.1) * overshoot
                jitter_y = (
                    math.sin(t * math.pi * 3) * random.uniform(0.5, 2.0)
                    + random.uniform(-1.0, 1.0)
                )
                await page.mouse.move(cx + eased, cy + jitter_y)
                base = 0.016 if (t < 0.2 or t > 0.85) else 0.008
                # ★ 靠近终点时减速（精确对齐拼图）
                if t > 0.85:
                    base *= 1.5
                await asyncio.sleep(base + random.uniform(0, 0.006))

            # ★ 终点微调
            final_x = cx + dist
            await page.mouse.move(final_x, cy + random.uniform(-0.3, 0.3))
            await asyncio.sleep(random.uniform(0.04, 0.08))

            await asyncio.sleep(random.uniform(0.06, 0.12))
            await page.mouse.up()
            await asyncio.sleep(0.8)

            # 判断是否成功
            try:
                if not await handle.is_visible():
                    return
            except Exception:
                return

            for text in ["验证成功", "验证通过", "success", "passed", "完成验证"]:
                try:
                    if await page.locator(f"text={text}").first.is_visible():
                        return
                except Exception:
                    pass

            if attempt < max_retries - 1:
                for refresh_sel in [".btn-refresh", ".captcha-refresh", "[class*='refresh']"]:
                    try:
                        el = page.locator(refresh_sel).first
                        if await el.is_visible():
                            await el.click()
                            break
                    except Exception:
                        pass
                await asyncio.sleep(1.0)
                drag_distance = None  # 下次重新检测缺口

        raise SkillExecutionError(
            idx, "slide_captcha",
            f"拼图验证重试 {max_retries} 次后仍未通过"
        )

    async def _detect_puzzle_gap_for_sop(self, page, handle_x: float) -> float:
        """
        ★ SOP 执行器专用: 简化版拼图缺口检测。
        找到 bg 和 piece 的 canvas/img，截图后用 ddddocr 或 OpenCV 检测缺口。
        """
        try:
            import asyncio as _asyncio
            await _asyncio.sleep(0.3)

            # 找页面上可见的 canvas/img（可能是拼图背景和碎片）
            elements = await page.evaluate("""() => {
                const els = [...document.querySelectorAll('canvas,img')].filter(el => {
                    const r = el.getBoundingClientRect();
                    const s = window.getComputedStyle(el);
                    if (s.display==='none'||s.visibility==='hidden') return false;
                    return r.width > 50 && r.height > 30;
                }).map((el,i) => {
                    const r = el.getBoundingClientRect();
                    const cls = (typeof el.className==='string'?el.className:'').toLowerCase();
                    return {
                        i, tag: el.tagName.toLowerCase(), cls,
                        left:r.left, top:r.top, width:r.width, height:r.height,
                        area: r.width*r.height,
                        pos: window.getComputedStyle(el).position,
                    };
                });
                // 按面积排序
                els.sort((a,b) => b.area - a.area);
                return els;
            }""")

            if not elements or len(elements) < 2:
                return -1.0

            # 最大 = bg，第二大 = piece
            bg_info = elements[0]
            piece_info = elements[1]

            # 截图
            all_locs = page.locator("canvas,img")
            bg_shot = await all_locs.nth(bg_info["i"]).screenshot(timeout=3000)
            piece_shot = await all_locs.nth(piece_info["i"]).screenshot(timeout=3000)

            if not bg_shot or not piece_shot:
                return -1.0

            gap_x_img = -1.0

            # 方法1: ddddocr
            try:
                from ddddocr import DdddOcr
                try:
                    det = DdddOcr(det=False, ocr=False, show_ad=False)
                except TypeError:
                    det = DdddOcr(det=False, ocr=False)
                res = det.slide_match(piece_shot, bg_shot, simple_target=True)
                gap_x_img = float(res["target"][0])
                if gap_x_img <= 2:
                    res2 = det.slide_match(bg_shot, piece_shot, simple_target=True)
                    gap_x_img = float(res2["target"][0])
            except Exception:
                pass

            # 方法2: OpenCV
            if gap_x_img <= 2:
                try:
                    import cv2
                    import numpy as np
                    bg_arr = np.frombuffer(bg_shot, np.uint8)
                    pc_arr = np.frombuffer(piece_shot, np.uint8)
                    bg_gray = cv2.imdecode(bg_arr, cv2.IMREAD_GRAYSCALE)
                    pc_gray = cv2.imdecode(pc_arr, cv2.IMREAD_GRAYSCALE)
                    if bg_gray is not None and pc_gray is not None:
                        bg_edge = cv2.Canny(bg_gray, 100, 200)
                        pc_edge = cv2.Canny(pc_gray, 100, 200)
                        if pc_edge.shape[0] <= bg_edge.shape[0] and pc_edge.shape[1] <= bg_edge.shape[1]:
                            result = cv2.matchTemplate(bg_edge, pc_edge, cv2.TM_CCOEFF_NORMED)
                            _, max_val, _, max_loc = cv2.minMaxLoc(result)
                            if max_val > 0.15:
                                gap_x_img = float(max_loc[0])
                except Exception:
                    pass

            if gap_x_img <= 2:
                return -1.0

            # 换算页面坐标
            page_w = bg_info["width"]
            canvas_w = page_w  # SOP 简化: 假定 canvas 与渲染尺寸一致
            scale = page_w / canvas_w if canvas_w > 0 else 1.0
            gap_page_x = bg_info["left"] + gap_x_img * scale

            # 使用 piece 当前 x 坐标（优于 handle_x）
            piece_current_x = piece_info["left"]
            dist = gap_page_x - piece_current_x
            print(f"  🧩 [SOP puzzle] gap_page_x={gap_page_x:.1f} piece_x={piece_current_x:.1f} dist={dist:.1f}")
            return max(dist, 5.0)

        except Exception as e:
            print(f"  ⚠️ [SOP puzzle] 缺口检测失败: {e}")
            return -1.0

    # ==================== Locator 构建 ====================

    def _build_locator(self, target: Dict[str, Any]):
        """
        将 JSON target 描述转化为 Playwright Locator。

        支持的 target 字段:
        - role + name:         page.get_by_role(role, name=name)
        - role + text_matches: page.get_by_role(role, name=re.compile(text))
        - text:                page.get_by_text(text)
        - label:               page.get_by_label(label)
        - placeholder:         page.get_by_placeholder(placeholder)
        - selector:            page.locator(selector)  (CSS/XPath 兜底)
        - test_id:             page.get_by_test_id(test_id)
        """
        if not target or not isinstance(target, dict):
            raise ValueError("target 为空或格式错误，无法构建 Locator")

        role = target.get("role", "").strip()
        name = target.get("name", "").strip()
        text_matches = target.get("text_matches", "").strip()
        text = target.get("text", "").strip()
        label = target.get("label", "").strip()
        placeholder = target.get("placeholder", "").strip()
        selector = target.get("selector", "").strip()
        test_id = target.get("test_id", "").strip()
        nth = target.get("nth")  # 如果有多个匹配，取第 N 个

        locator = None

        # 优先级: role > label > placeholder > text > test_id > selector
        if role:
            kwargs = {}
            if text_matches:
                kwargs["name"] = re.compile(text_matches, re.IGNORECASE)
            elif name:
                kwargs["name"] = re.compile(re.escape(name), re.IGNORECASE)
            locator = self.page.get_by_role(role, **kwargs)
        elif label:
            locator = self.page.get_by_label(
                re.compile(re.escape(label), re.IGNORECASE)
            )
        elif placeholder:
            locator = self.page.get_by_placeholder(
                re.compile(re.escape(placeholder), re.IGNORECASE)
            )
        elif text:
            locator = self.page.get_by_text(
                re.compile(re.escape(text), re.IGNORECASE)
            )
        elif test_id:
            locator = self.page.get_by_test_id(test_id)
        elif selector:
            locator = self.page.locator(selector)
        else:
            raise ValueError(f"target 中缺少有效定位字段: {target}")

        # 支持 nth 选取 (从 0 开始)
        if nth is not None:
            locator = locator.nth(int(nth))

        return locator

    # ==================== 变量替换 ====================

    @staticmethod
    def _resolve_variables(text: str, variables: Dict[str, str]) -> str:
        """
        将文本中的 {VARIABLE_NAME} 占位符替换为 variables 中的实际值。
        未匹配的占位符保持原样。
        """
        if not text or not variables:
            return text

        def replacer(match):
            key = match.group(1)
            return variables.get(key, match.group(0))

        return re.sub(r'\{([A-Z_][A-Z0-9_]*)\}', replacer, text)