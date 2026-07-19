import os, sys, json, asyncio, html
from pathlib import Path
from datetime import datetime
from typing import Optional

_no_proxy = os.environ.get("NO_PROXY", "")
_localhost_entries = "localhost,127.0.0.1,0.0.0.0,::1"
if _localhost_entries not in _no_proxy:
    os.environ["NO_PROXY"] = f"{_no_proxy},{_localhost_entries}" if _no_proxy else _localhost_entries
    os.environ["no_proxy"] = os.environ["NO_PROXY"]  # 兼容大小写

sys.path.insert(0, str(Path(__file__).parent))

import gradio as gr
from agent import (
    GeoNavigator, AgentConfig, SYSTEM_PROMPT,
    MODEL_REGISTRY, get_provider_choices, parse_provider_choice, get_available_providers,
    extract_reasoning_content, reasoning_request_kwargs
)
from tool_schemas import TOOLS_SCHEMA

# ============== Agent ==============

_agent: Optional[GeoNavigator] = None


def get_agent() -> GeoNavigator:
    global _agent
    if _agent is None:
        _agent = GeoNavigator(AgentConfig.from_env())
    return _agent


def run_async(coro):
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed(): raise RuntimeError
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


# ============== 模型切换 ==============

def do_switch_model(choice: str):
    provider_key = parse_provider_choice(choice)
    agent = get_agent()
    if provider_key == agent.config.provider:
        return get_status(), f"当前已经是 {agent.config.model_provider.name}"
    result = agent.switch_model(provider_key)
    if result.get("success"):
        msg = result["message"]
    else:
        msg = f"❌ 切换失败: {result.get('error', '未知错误')}"
    return get_status(), msg


def get_current_model_choice() -> str:
    agent = get_agent()
    provider_key = agent.config.provider
    prov = MODEL_REGISTRY.get(provider_key)
    if prov:
        status = "✅" if prov.is_configured else "❌"
        vision_tag = "👁️" if prov.supports_vision else "📝"
        return f"{status} {vision_tag} {prov.name} ({provider_key})"
    return get_provider_choices()[0]


# ============== 代理设置 ==============

def do_set_proxy(proxy_url: str, proxy_enabled: bool):
    agent = get_agent()
    result = agent.set_proxy(proxy_url=proxy_url, enabled=proxy_enabled)
    msg = result.get("message", "")
    return get_status(), msg


def get_current_proxy_url() -> str:
    return get_agent().config.proxy_url


def get_current_proxy_enabled() -> bool:
    return get_agent().config.proxy_enabled


def do_test_proxy():
    agent = get_agent()
    proxy = agent.config.effective_proxy
    lines = []

    if not proxy:
        return "⚠️ 代理未启用，请先勾选「启用代理」并填写地址后点击「应用」"

    lines.append(f"🔍 测试代理: **{proxy}**\n")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    try:
        import aiohttp

        test_urls = [
            ("httpbin.org", "https://httpbin.org/ip"),
            ("Google", "https://www.google.com"),
            ("NASA Earthdata", "https://search.earthdata.nasa.gov/"),
        ]

        async def _test_aiohttp():
            results = []
            connector = aiohttp.TCPConnector(ssl=False)
            timeout = aiohttp.ClientTimeout(total=15, connect=10)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                for name, url in test_urls:
                    try:
                        async with session.get(url, proxy=proxy) as resp:
                            body = await resp.read()
                            results.append(f"✅ [aiohttp] {name}: HTTP {resp.status} ({len(body)} bytes)")
                    except Exception as e:
                        results.append(f"❌ [aiohttp] {name}: {str(e)[:100]}")
            return results

        aiohttp_results = loop.run_until_complete(_test_aiohttp())
        lines.extend(aiohttp_results)

        async def _test_browser():
            results = []
            try:
                from playwright.async_api import async_playwright
            except ImportError:
                return ["❌ [Browser] playwright 未安装"]

            pw = await async_playwright().start()
            br = await pw.chromium.launch(
                headless=True,
                args=[f'--proxy-server={proxy}', '--ignore-certificate-errors'],
            )
            ctx = await br.new_context(ignore_https_errors=True)
            page = await ctx.new_page()

            for name, url in [("Google", "https://www.google.com"),
                              ("NASA Earthdata", "https://search.earthdata.nasa.gov/")]:
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    status = resp.status if resp else 0
                    title = await page.title()
                    results.append(f"✅ [Browser] {name}: HTTP {status} — {title[:40]}")
                except Exception as e:
                    results.append(f"❌ [Browser] {name}: {str(e)[:100]}")

            await page.close(); await ctx.close(); await br.close(); await pw.stop()
            return results

        browser_results = loop.run_until_complete(_test_browser())
        lines.extend(browser_results)

    except Exception as e:
        lines.append(f"❌ 测试异常: {str(e)[:100]}")
    finally:
        loop.close()

    return "\n".join(lines)


# ============== ★ 工具预览 ==============

def _tp(name, args):
    if name == "browser":
        action = args.get("action", "?")
        ref = args.get("ref", "")
        url = args.get("url", "")[:45]
        text = args.get("text", "")[:15]
        at = args.get("action_type", "")
        if action == "navigate":
            return f"→ {url}"
        if action == "snapshot":
            return "unified"
        if action == "act":
            return f"{ref}.{at}({text})" if text else f"{ref}.{at}"
        if action == "click_download":
            return f"⬇ {ref}"
        if action == "scroll":
            return f'{args.get("direction", "down")} {args.get("pixels", 500)}px'
        if action == "screenshot":
            return args.get("filename", "(auto)")
        if action == "wait":
            return args.get("selector", "") or args.get("wait_text", "") or args.get("load_state", "")
        if action == "evaluate":
            return args.get("expression", "")[:35]
        if action == "get_content":
            return args.get("selector", "") or "(page)"
        if action == "tabs":
            return "(标签页)"
        if action == "upload":
            return f"{ref} ← {len(args.get('files', []))} 文件"
        if action == "close":
            return ""
        return action

    m = {
        "web_search": lambda a: a.get("query", ""),
        "download": lambda a: a.get("url", "")[:55],
        "web_fetch": lambda a: a.get("url", "")[:55],
        "ftp_download": lambda a: f'{a.get("host", "")}:{a.get("remote_path", "")}',
        "ftp_download_dir": lambda a: f'{a.get("host", "")}:{a.get("remote_path", "")}',
        "ftp_list": lambda a: f'{a.get("host", "")}:{a.get("remote_path", "/")}',
        "exec": lambda a: a.get("command", "")[:45],
        "read_file": lambda a: a.get("path", ""),
        "write_file": lambda a: a.get("path", ""),
        "list_dir": lambda a: a.get("path", "") or "(task_dir)",
        "geo_catalog": lambda a: a.get("category", "all"),
        "memory_store": lambda a: a.get("key", ""),
        "memory_recall": lambda a: a.get("key", "") or a.get("keyword", "") or a.get("category", ""),
        "memory_delete": lambda a: a.get("key", ""),
        "task_summary": lambda a: "",
        "get_datetime": lambda a: "",
        "captcha_detect": lambda a: "(自动检测)",
        "captcha_solve": lambda a: f'{a.get("captcha_type", "image")} {a.get("image_ref", "")}',
    }
    return m.get(name, lambda a: str(a)[:35])(args)


# ============== 思考动画 + 面板 ==============

THINKING_ANIM = (
    '<div style="display:inline-flex;align-items:center;gap:8px;padding:6px 0;">'
    '<span style="display:inline-block;font-size:1.3em;'
    'animation:geo-spin 2s linear infinite;">🌍</span>'
    '<span style="color:#3b82f6;font-weight:500;">正在思考</span>'
    '<span style="color:#3b82f6;" class="geo-dots">···</span>'
    '</div>'
)


def _think_html(steps, expanded=False):
    if not steps:
        return ""
    tool_count = len([s for s in steps if "🔧" in str(s)])
    has_reasoning = any(str(s).startswith("🧠") for s in steps)
    tag = "open" if expanded else ""
    parts = []
    for step in steps:
        raw = str(step)
        safe = html.escape(raw).replace("\n", "<br>")
        if raw.startswith("🧠"):
            style = "padding:5px 0;color:#475569;font-size:0.85em;line-height:1.55;"
        elif "🔧" in raw:
            style = "padding:3px 0;color:#2563eb;font-size:0.85em;"
        elif "❌" in raw:
            style = "padding:2px 0 2px 18px;color:#dc2626;font-size:0.83em;"
        elif "✅" in raw or "🌐" in raw:
            style = "padding:2px 0 2px 18px;color:#16a34a;font-size:0.83em;"
        else:
            style = "padding:2px 0 2px 18px;color:#666;font-size:0.83em;"
        parts.append(f'<div style="{style}">{safe}</div>')
    body = "\n".join(parts)
    label = "推理与工具调用过程" if has_reasoning else "工具调用过程"
    return (
        f'<details {tag} style="background:#f0f5ff;border:1px solid #d0d9e8;'
        f'border-radius:8px;padding:8px 14px;margin:8px 0;">'
        f'<summary style="cursor:pointer;font-weight:600;color:#3b82f6;font-size:0.88em;">'
        f'🔧 {label} ({tool_count} 步)</summary>{body}</details>'
    )

# ============== 核心对话 ==============

def user_submit(user_message, history):
    if not user_message or not user_message.strip():
        return "", user_message, history or []
    history = (history or []) + [{"role": "user", "content": user_message}]
    return "", user_message, history


async def chat_process(saved_message, history):
    if not saved_message or not saved_message.strip():
        yield history, get_status()
        return

    agent = get_agent()
    cfg = agent.config

    history = history + [{"role": "assistant", "content": THINKING_ANIM}]
    yield history, get_status()

    if not getattr(agent, '_task_start_time', None):
        agent._task_start_time = datetime.now()

    # ★ 同步模块开关
    agent._sync_ablation_to_executor()
    agent._refresh_system_prompt()

    thinking = []
    full = ""
    rounds = 0
    tc_list = []

    try:
        await agent._prefetch_memory_for_task(saved_message)

        ctx = agent.tool_executor.short_memory.get_context_summary()
        ctx_fp = agent.tool_executor.short_memory.get_fingerprint()
        enriched = saved_message
        if ctx_fp != agent._last_ctx_fingerprint:
            if ctx and ctx != "（暂无上下文）":
                enriched = f"{saved_message}\n\n[会话上下文: {ctx}]"
                agent._last_ctx_fingerprint = ctx_fp
        agent.messages.append({"role": "user", "content": enriched})

        while rounds < cfg.max_tool_rounds:
            rounds += 1
            remaining_rounds = cfg.max_tool_rounds - rounds
            if remaining_rounds <= 5 and not agent._step_budget_warning_sent:
                agent.messages.append({
                    "role": "user",
                    "content": (
                        f"[执行监测: STEP_BUDGET_LOW] 仅剩 {remaining_rounds} 个工具轮次。"
                        "请核对当前目标、已完成节点和阻塞原因；停止重复操作，必要时改用其他路径。"
                    ),
                })
                agent._step_budget_warning_sent = True

            agent._trim_messages_safely()

            try:
                resp = await agent.async_client.chat.completions.create(
                    model=cfg.model, messages=agent.messages,
                    tools=TOOLS_SCHEMA, max_tokens=cfg.max_tokens,
                    temperature=cfg.temperature, stream=False,
                    **reasoning_request_kwargs(cfg),
                )
                m = resp.choices[0].message
                content = m.content or ""
                reasoning = extract_reasoning_content(m)
                if reasoning:
                    agent._record_reasoning(reasoning)
                    preview = reasoning
                    if len(preview) > 4000:
                        preview = preview[:4000] + "\n[推理内容已截断，完整内容保存在 reasoning_trace]"
                    thinking.append(f"🧠 [{cfg.model_provider.name} 推理]\n{preview}")
                tc_list = []
                if m.tool_calls:
                    for tc in m.tool_calls:
                        tc_list.append({"id": tc.id, "type": "function",
                                        "function": {"name": tc.function.name,
                                                     "arguments": tc.function.arguments}})
                asst = {"role": "assistant", "content": content or ""}
                if tc_list:
                    asst["tool_calls"] = tc_list
                if hasattr(resp, "usage") and resp.usage:
                    agent.stats["tokens_used"] += resp.usage.total_tokens
            except Exception as e:
                import traceback
                err_msg = str(e)

                if "context length" in err_msg.lower() or "maximum" in err_msg.lower():
                    thinking.append(f"⚠️ Token 溢出({agent._estimate_total_tokens():,})，执行紧急裁剪...")
                    system_msg = agent.messages[0]
                    half = max(6, len(agent.messages) // 2)
                    agent.messages = [system_msg] + agent.messages[-half:]
                    agent._purge_old_images(keep_last_n=0)
                    agent._compress_old_tool_results(keep_recent_n=2)
                    while len(agent.messages) > 2 and agent.messages[1].get("role") == "tool":
                        agent.messages.pop(1)
                    thinking.append(f"  └─ 裁剪后: {agent._estimate_total_tokens():,} tokens，重试中...")
                    live = _think_html(thinking, expanded=True) + "\n\n" + THINKING_ANIM
                    history[-1] = {"role": "assistant", "content": live}
                    yield history, get_status()
                    continue

                err = f"❌ [{cfg.model_provider.name}] API错误: {e}"
                thinking.append(err)
                try:
                    with open("geonavigator_error.log", "a", encoding="utf-8") as f:
                        f.write(f"\n{'=' * 60}\n{datetime.now().isoformat()}\n{traceback.format_exc()}")
                except:
                    pass
                agent.messages.append({"role": "assistant", "content": err})
                full = err
                break

            agent.messages.append(asst)
            if content: full += content
            if not tc_list:
                try:
                    await agent._on_task_complete()
                except Exception:
                    pass
                break

            vision_payload = None
            # ★ 重置待注入文本
            agent._pending_text_injection = ""

            for tc in tc_list:
                tn = tc["function"]["name"]
                try:
                    ta = json.loads(tc["function"]["arguments"])
                except:
                    ta = {}
                thinking.append(f"🔧 [{tn}] {_tp(tn, ta)}")
                agent.stats["tool_calls"] += 1
                try:
                    res = await agent.tool_executor.execute_tool(tn, ta)
                except Exception as e:
                    res = json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)
                    agent.tool_executor.short_memory.add("error", {"tool": tn, "message": str(e)[:200]})

                res = await agent._monitor_and_recover(tn, ta, res)

                rd = agent._format_tool_result(res, tn)
                thinking.append(f"  └─ {rd}")

                if tn in ("download", "ftp_download", "ftp_download_dir"):
                    try:
                        d = json.loads(res)
                        if d.get("success"):
                            agent.stats["downloads"] += 1
                            if tn == "ftp_download_dir" and d.get("is_dir_download"):
                                agent._ftp_dir_download_completed = True
                                agent._ftp_dir_download_info = {k: d.get(k, 0) for k in
                                                                ("total_files", "total_size_gb", "total_size_mb")}
                    except:
                        pass
                elif tn == "browser" and ta.get("action") in ("click_download", "act"):
                    try:
                        d = json.loads(res)
                        if d.get("downloads"):
                            agent.stats["downloads"] += len(d["downloads"])
                    except:
                        pass

                if tn == "memory_store":
                    try:
                        if json.loads(res).get("success"): agent._refresh_system_prompt()
                    except:
                        pass

                slimmed_res = agent._slim_result(res)
                agent.messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": slimmed_res,
                })

                if tn == "browser":
                    agent._drop_historical_dom_results()

                agent._check_progress(tn, res, ta)
                agent._extract_vision_payload(res, tn, ta)

            loop_warning = agent._detect_loop(tc_list)
            if loop_warning:
                thinking.append(f"⚠️ {loop_warning[:60]}...")
                agent.messages.append({"role": "user", "content": loop_warning})
                if agent._idle_rounds >= 8:
                    agent.messages.append({"role": "user", "content":
                        "[系统强制指令] 请立即停止工具调用，汇报当前状态。"})
                    try:
                        sr = await agent.async_client.chat.completions.create(
                            model=cfg.model, messages=agent.messages,
                            max_tokens=cfg.max_tokens, temperature=cfg.temperature, stream=False)
                        sc = sr.choices[0].message.content or ""
                        agent.messages.append({"role": "assistant", "content": sc})
                        full += "\n\n⚠️ **任务遇到困难**\n\n" + sc
                    except:
                        full += "\n\n⚠️ 任务反复尝试未能成功。"

                    try:
                        await agent._on_task_complete()
                    except Exception:
                        pass
                    break


            if tc_list:
                tool_names = [tc.get("function", {}).get("name", "") for tc in tc_list]
                if any(tn == "browser" for tn in tool_names):
                    current_url = getattr(agent, "_last_browser_url", "") or "(未知)"
                    text_inject = (
                        f"[系统提示] 浏览器操作完毕，纯文本模式。"
                        f"\n当前URL: {current_url}"
                        f"\n请依赖工具返回的 JSON 结果中的 elements 列表判断状态。"
                    )
                    if getattr(agent, "som_enabled", True):
                        text_inject += (
                            f"\n★ 每个元素包含以下 Text-SoM 字段:"
                            f"\n  - position: '(x,y) 宽x高' 表示元素在页面上的像素坐标和尺寸"
                            f"\n  - context: 元素所在区域 (dialog=弹窗, nav=导航, form=表单, header=头部)"
                            f"\n  - has_bg: 有醒目背景色的按钮 (通常是主操作按钮)"
                            f"\n  - layout_summary: 页面整体布局概览"
                        )
                    text_inject += "\n点击按钮后如果没有跳转，说明弹出了面板，需要再次 snapshot。"
                    pending = getattr(agent, "_pending_text_injection", "")
                    if pending:
                        text_inject += f"\n\n📖 【重要参考信息】\n{pending}"
                    agent.messages.append({"role": "user", "content": text_inject})
                else:
                    pending = getattr(agent, "_pending_text_injection", "")
                    if pending:
                        agent.messages.append({
                            "role": "user",
                            "content": f"📖 【参考信息更新】\n{pending}",
                        })

            if getattr(agent, "_ftp_dir_download_completed", False):
                info = agent._ftp_dir_download_info
                agent._ftp_dir_download_completed = False
                agent._ftp_dir_download_info = {}
                sz = f"{info.get('total_size_gb', '?')} GB" if info.get(
                    'total_size_gb') else f"{info.get('total_size_mb', '?')} MB"
                agent.messages.append({"role": "user",
                                       "content": f"[系统提示: FTP目录下载已启动！{info.get('total_files', '?')}文件, {sz}。请立即总结。]"})

            live = _think_html(thinking, expanded=True)
            live += "\n\n" + (full + "\n\n" if full else "") + THINKING_ANIM
            history[-1] = {"role": "assistant", "content": live}
            yield history, get_status()

        if rounds >= cfg.max_tool_rounds and tc_list:
            agent.messages.append({"role": "user",
                                   "content": "[执行诊断: STEP_BUDGET_EXHAUSTED] 工具轮数已达上限，请总结当前完成状态和阻塞原因。"})
            try:
                sr = await agent.async_client.chat.completions.create(
                    model=cfg.model, messages=agent.messages,
                    max_tokens=cfg.max_tokens, temperature=cfg.temperature, stream=False)
                st = sr.choices[0].message.content or ""
                agent.messages.append({"role": "assistant", "content": st})
                full += "\n\n📋 **任务总结**\n\n" + st
            except:
                full += f"\n\n⚠️ 工具轮数耗尽({cfg.max_tool_rounds}轮)。"

            try:
                await agent._on_task_complete()
            except Exception:
                pass

    except Exception as e:
        import traceback
        err = f"❌ 意外错误: {str(e)}"
        print(f"⚠️ [chat_process] 异常: {traceback.format_exc()}")
        if full:
            full += f"\n\n{err}"
        else:
            full = err
        thinking.append(err)

    final = ""
    if thinking:
        final = _think_html(thinking, expanded=False) + "\n\n"
    final += full
    if history:
        history[-1] = {"role": "assistant", "content": final}

    try:
        if hasattr(agent, '_print_task_stats'):
            agent._print_task_stats()
    except Exception:
        pass

    yield history, get_status()
# ============== 下载管理面板 ==============

def _fmt_size(size_bytes: int) -> str:
    if size_bytes < 1024: return f"{size_bytes} B"
    elif size_bytes < 1024 ** 2: return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 ** 3: return f"{size_bytes / 1024 ** 2:.1f} MB"
    else: return f"{size_bytes / 1024 ** 3:.2f} GB"


def _progress_bar(percent: float, width: int = 15) -> str:
    if percent < 0: return "⏳ 下载中..."
    filled = int(width * percent / 100)
    return f"`{'█' * filled}{'░' * (width - filled)}` {percent:.0f}%"


def get_download_panel():
    agent = get_agent()
    lines = []

    status = agent.tool_executor.get_download_status()
    active = status.get("active", [])

    if active:
        lines.append('<div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:10px 14px;margin-bottom:12px;">')
        lines.append('<div style="font-weight:600;color:#1d4ed8;margin-bottom:6px;">⏬ 正在下载</div>')
        for dl in active:
            fname = dl.get("filename", "?")
            pct = dl.get("percent", -1)
            if dl["type"] == "ftp_dir":
                done = dl.get("completed_files", 0)
                total = dl.get("total_files", 0)
                bar_w = int(max(0, min(100, pct)))
                lines.append(f'<div style="margin:4px 0;">')
                lines.append(f'<div style="font-size:0.85em;">📦 FTP目录 — {done}/{total} 文件</div>')
                lines.append(f'<div style="background:#e2e8f0;border-radius:4px;height:8px;margin:3px 0;">'
                             f'<div style="background:#3b82f6;height:8px;border-radius:4px;width:{bar_w}%;"></div></div>')
                lines.append(f'<div style="font-size:0.78em;color:#64748b;">{pct:.0f}% — {dl.get("total_mb", 0)} MB</div>')
                lines.append('</div>')
            elif dl["type"] == "ftp":
                lines.append(f'<div style="font-size:0.85em;margin:3px 0;">📄 <code>{fname}</code> ⏳ 后台下载中</div>')
            elif dl["type"] == "browser":
                lines.append(f'<div style="font-size:0.85em;margin:3px 0;">🌐 <code>{fname}</code> ⏳ 浏览器下载中</div>')
            else:
                dl_mb = dl.get("downloaded_mb", 0)
                total_mb = dl.get("total_mb", 0)
                if total_mb > 0 and pct >= 0:
                    bar_w = int(max(0, min(100, pct)))
                    lines.append(f'<div style="margin:4px 0;">')
                    lines.append(f'<div style="font-size:0.85em;">📄 <code>{fname}</code></div>')
                    lines.append(f'<div style="background:#e2e8f0;border-radius:4px;height:8px;margin:3px 0;">'
                                 f'<div style="background:#3b82f6;height:8px;border-radius:4px;width:{bar_w}%;"></div></div>')
                    lines.append(f'<div style="font-size:0.78em;color:#64748b;">{pct:.0f}% — {dl_mb:.1f}/{total_mb:.1f} MB</div>')
                    lines.append('</div>')
                else:
                    lines.append(f'<div style="font-size:0.85em;margin:3px 0;">📄 <code>{fname}</code> ⏳ {dl_mb:.1f} MB</div>')
        lines.append('</div>')

    downloads_dir = agent.tool_executor.download_dir
    if not downloads_dir.exists():
        if not active:
            lines.append('*暂无下载文件*')
        return "\n".join(lines)

    items = sorted(downloads_dir.iterdir(), key=lambda x: x.name, reverse=True)
    dirs = [d for d in items if d.is_dir() and not d.name.startswith('.')]
    loose_files = [f for f in items if f.is_file() and not f.name.startswith('.')]

    if not dirs and not loose_files and not active:
        lines.append('*暂无下载文件*')
        return "\n".join(lines)

    # 【修改点 1】: 文件管理后面显示当前下载目录地址
    lines.append(f'<div style="font-weight:600;margin:8px 0 4px 0;">📁 文件管理 <span style="font-size:0.8em;font-weight:normal;color:#64748b;">({downloads_dir.absolute()})</span></div>')

    for d in dirs:
        # 非截图文件（用于显示下载成果）
        sub_files = sorted(
            [f for f in d.rglob("*") if f.is_file() and not f.name.startswith('.')
             and "screenshots" not in str(f.relative_to(d))],
            key=lambda x: x.stat().st_mtime, reverse=True
        )
        # 截图文件单独统计
        shot_files = sorted(
            [f for f in d.rglob("*") if f.is_file()
             and "screenshots" in str(f.relative_to(d))],
            key=lambda x: x.stat().st_mtime, reverse=True
        )
        total_size = sum(f.stat().st_size for f in sub_files) if sub_files else 0
        sz_str = _fmt_size(total_size)
        fc = len(sub_files)

        name = d.name
        if name == "screenshot":
            shot_files = sorted([f for f in d.rglob("*") if f.is_file()],
                                key=lambda x: x.stat().st_mtime, reverse=True)
            shot_count = len(shot_files)
            shot_size = sum(f.stat().st_size for f in shot_files)
            lines.append(
                f'<details style="margin:2px 0;border:1px solid #e2e8f0;border-radius:6px;padding:4px 8px;">'
                f'<summary style="cursor:pointer;font-size:0.88em;color:#475569;">'
                f'📸 截图 — {shot_count} 张 — {_fmt_size(shot_size)}</summary>'
                f'<div style="font-size:0.8em;color:#94a3b8;padding:4px 0 2px 16px;">截图文件不展示</div>'
                f'</details>'
            )
            continue

        label = name
        if name.startswith("task_"):
            parts = name.split("_", 3)
            if len(parts) >= 3:
                date_str = parts[1]
                date_label = f"{date_str[4:6]}-{date_str[6:8]}" if len(date_str) == 8 else date_str
                desc = parts[3] if len(parts) > 3 else ""
                label = f"{desc} ({date_label})" if desc else f"任务 ({date_label})"

        lines.append(
            f'<details style="margin:2px 0;border:1px solid #e2e8f0;border-radius:6px;padding:4px 8px;">'
            f'<summary style="cursor:pointer;font-size:0.88em;">'
            f'📂 <b>{label}</b> — {fc} 文件 — {sz_str}</summary>'
            f'<div style="padding:4px 0 2px 16px;font-size:0.82em;">'
        )

        for sf in sub_files[:20]:
            try:
                sf_size = _fmt_size(sf.stat().st_size)
                rel = sf.relative_to(d)
                # 【修改点 2】: 文件夹内的每个文件后面追加绝对地址 sf.absolute()
                if len(rel.parts) > 1:
                    lines.append(f'<div style="color:#64748b;">📄 <code>{rel}</code> — {sf_size} <span style="color:#94a3b8;">({sf.absolute()})</span></div>')
                else:
                    lines.append(f'<div style="color:#334155;">📄 <code>{sf.name}</code> — {sf_size} <span style="color:#94a3b8;">({sf.absolute()})</span></div>')
            except Exception:
                pass

        if len(sub_files) > 20:
            lines.append(f'<div style="color:#94a3b8;">… 还有 {len(sub_files) - 20} 个文件</div>')

        # 截图子目录摘要
        if shot_files:
            latest_shot = shot_files[0].name
            shot_size = _fmt_size(sum(f.stat().st_size for f in shot_files))
            lines.append(
                f'<div style="color:#7c3aed;font-size:0.82em;margin-top:4px;">'
                f'📸 截图 {len(shot_files)} 张 ({shot_size}) — 最新: <code>{latest_shot}</code>'
                f'</div>'
            )

        lines.append('</div></details>')

    for f in loose_files:
        try:
            # 【修改点 3】: 根目录下的独立文件后面追加绝对地址 f.absolute()
            lines.append(f'<div style="font-size:0.85em;margin:2px 0;">📄 <code>{f.name}</code> — {_fmt_size(f.stat().st_size)} <span style="color:#94a3b8;">({f.absolute()})</span></div>')
        except Exception:
            pass

    return "\n".join(lines)

# ============== 侧边栏状态 ==============

def get_status():
    a = get_agent()
    s = a.get_stats()
    now = datetime.now()
    wd = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    p = a.config.model_provider

    lines = [
        f"🤖 **{p.name}** (`{p.model}`)",
        f"🕐 {now.strftime('%Y-%m-%d %H:%M')} {wd[now.weekday()]}",
        f"🔧 工具: **{s['tool_calls']}**　📥 下载: **{s['downloads']}**　🛠 恢复: **{s.get('recovery_events', 0)}**",
    ]

    est_tokens = s.get("estimated_tokens", 0)
    budget = s.get("token_budget", 0)
    if budget > 0 and est_tokens > 0:
        usage_pct = min(100, round(est_tokens / budget * 100))
        bar_filled = usage_pct // 10
        bar = '█' * bar_filled + '░' * (10 - bar_filled)
        if usage_pct >= 80: color_hint = "🔴"
        elif usage_pct >= 50: color_hint = "🟡"
        else: color_hint = "🟢"
        lines.append(f"📊 Token: **{est_tokens // 1000}K**/{budget // 1000}K "
                      f"`{bar}` {usage_pct}% {color_hint}")
    elif budget > 0:
        lines.append(f"📊 Token: 0/{budget // 1000}K 🟢")

    msg_count = s.get("message_count", 0)
    if msg_count > 0:
        lines.append(f"💬 消息: **{msg_count}** 条")

    proxy_info = s.get("proxy", {})
    if proxy_info.get("enabled") and proxy_info.get("effective"):
        lines.append(f"🌐 代理: **{proxy_info['effective']}**")
    else:
        lines.append("🌐 代理: 未启用")

    mem = a.tool_executor.memory
    cred_count = sum(1 for v in mem.memories.values() if v.get("category") == "credential")
    if cred_count > 0:
        lines.append(f"🔑 凭证: **{cred_count}** 个")
    td = s.get("current_task_dir", "")
    if td:
        lines.append(f"📁 任务: `{Path(td).name}`")

    # ★★★ 模块设置状态 ★★★
    agent = get_agent()
    modules_off = []
    if not getattr(agent, "som_enabled", True): modules_off.append("TextSoM=OFF")
    if not getattr(agent, "sop_enabled", True): modules_off.append("SOP=OFF")
    if not getattr(agent, "container_enabled", False): modules_off.append("容器验证=OFF")
    if modules_off:
        lines.append("⚙️ 模块: **" + ", ".join(modules_off) + "**")
    return "\n".join(lines)


def do_clear():
    get_agent().reset()
    return [], get_status(), get_download_panel()


def do_newtask():
    get_agent().start_new_task("web_task")
    return get_status(), get_download_panel()


# ============== ★★★ 模块设置 ★★★ ==============

def do_toggle_som(enabled: bool):
    agent = get_agent()
    agent.som_enabled = enabled
    agent._sync_ablation_to_executor()
    status = "✅ 已启用" if enabled else "❌ 已关闭"
    print(f"⚙️ [模块] Text-SoM 空间字段: {status}")
    return get_status()


def do_toggle_sop(enabled: bool):
    agent = get_agent()
    agent.sop_enabled = enabled
    agent._sync_ablation_to_executor()
    agent._refresh_system_prompt()
    status = "✅ 已启用" if enabled else "❌ 已关闭"
    print(f"⚙️ [模块] SOP (人工+自愈): {status}")
    return get_status()


def do_toggle_auto_screenshot(enabled: bool):
    agent = get_agent()
    agent.auto_screenshot_enabled = enabled
    agent._sync_ablation_to_executor()
    if enabled:
        agent.tool_executor.browser_router._screenshot_counter = 0
    status = "✅ 已启用" if enabled else "❌ 已关闭"
    print(f"⚙️ [模块] 自动截图: {status}")
    return get_status()


def do_toggle_container(enabled: bool):
    agent = get_agent()
    agent.set_container_enabled(enabled)
    status = "✅ 已启用" if enabled else "❌ 已关闭"
    print(f"⚙️ [模块] 容器脚本验证: {status}")
    if enabled:
        print("   需要已安装并启动 Docker 或 Podman；运行时不可用时任务仍可使用内置格式验证。")
    return get_status()


def get_latest_screenshot():
    """返回最新截图的本地路径，供 gr.Image 实时预览"""
    try:
        agent = get_agent()
        downloads_dir = agent.tool_executor.download_dir
        all_shots = sorted(
            [f for f in downloads_dir.rglob("*.png")
             if "screenshots" in str(f)],
            key=lambda x: x.stat().st_mtime,
            reverse=True
        )
        return str(all_shots[0]) if all_shots else None
    except Exception:
        return None


def do_refresh():
    return get_status(), get_download_panel()


# ============== CSS ==============

CUSTOM_CSS = """
@keyframes geo-spin {
    0% { transform: rotate(0deg); }
    100% { transform: rotate(360deg); }
}
@keyframes geo-dot-pulse {
    0%, 100% { opacity: 0.2; }
    50% { opacity: 1; }
}
.geo-dots { animation: geo-dot-pulse 1.5s ease-in-out infinite; }
#input-row { padding-top: 8px; }
.message-wrap .avatar-container img,
.message-wrap .avatar-container {
    border-radius: 50% !important;
}
"""

# ============== 头像 ==============

USER_AVATAR_RAW = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>
<circle cx='50' cy='50' r='50' fill='#4A90D9'/>
<circle cx='50' cy='38' r='14' fill='white'/>
<ellipse cx='50' cy='72' rx='22' ry='16' fill='white'/>
</svg>"""

AGENT_AVATAR_RAW = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>
<circle cx='50' cy='50' r='50' fill='#16a34a'/>
<text x='50' y='62' text-anchor='middle' font-size='48'>🌍</text>
</svg>"""

USER_AVATAR_PATH = os.path.join(os.path.dirname(__file__), "user_avatar.svg")
AGENT_AVATAR_PATH = os.path.join(os.path.dirname(__file__), "agent_avatar.svg")

with open(USER_AVATAR_PATH, "w", encoding="utf-8") as f: f.write(USER_AVATAR_RAW)
with open(AGENT_AVATAR_PATH, "w", encoding="utf-8") as f: f.write(AGENT_AVATAR_RAW)

# ============== 界面构建 ==============

with gr.Blocks(title="GeoNavigator 🌍") as demo:
    with gr.Sidebar(open=True, width=340):
        gr.Markdown("### 🌍 GeoNavigator V1")
        gr.Markdown("*基于智能体的地球表层系统开放科学实体数据智能下载系统 ——— 纯语言模型驱动*", elem_id="subtitle")

        with gr.Accordion("🤖 模型选择", open=True):
            model_dropdown = gr.Dropdown(
                choices=get_provider_choices(),
                value=get_current_model_choice(),
                label="选择模型",
                interactive=True,
            )
            model_msg = gr.Markdown("")

        with gr.Accordion("🌐 代理设置", open=False):
            proxy_enabled_cb = gr.Checkbox(
                label="启用代理",
                value=get_current_proxy_enabled(),
                interactive=True,
            )
            proxy_url_input = gr.Textbox(
                label="代理地址",
                value=get_current_proxy_url(),
                placeholder="http://127.0.0.1:7890",
                interactive=True,
            )
            with gr.Row():
                proxy_apply_btn = gr.Button("应用", size="sm", variant="secondary", scale=1)
                proxy_test_btn = gr.Button("🔍 测试连通", size="sm", variant="secondary", scale=1)
            proxy_msg = gr.Markdown("")
            gr.Markdown(
                "<small style='color:#888;'>"
                "支持 HTTP/HTTPS/SOCKS5 代理<br>"
                "示例: `http://127.0.0.1:7890`<br>"
                "修改后点击「应用」生效"
                "</small>"
            )


        with gr.Accordion("⚙️ 模块设置", open=False):
            gr.Markdown(
                "<small>独立控制各子系统的开关。"
                "凭证记忆永远可用，不可关闭。</small>"
            )
            som_toggle = gr.Checkbox(
                label="Text-SoM 空间字段",
                value=True,
                interactive=True,
                info="关闭后不生成position/context/has_bg等空间语义字段",
            )
            sop_toggle = gr.Checkbox(
                label="SOP 系统 (人工 + 自愈)",
                value=True,
                interactive=True,
                info="关闭后不加载 sops/ 操作指南、不执行 System1 回放、不自动演化 SOP",
            )
            auto_screenshot_toggle = gr.Checkbox(
                label="📸 自动截图",
                value=False,
                interactive=True,
                info="每次浏览器动作后自动保存截图到 downloads/<任务>/screenshots/",
            )
            container_toggle = gr.Checkbox(
                label="容器脚本验证 (Docker/Podman)",
                value=getattr(get_agent(), "container_enabled", False),
                interactive=True,
                info="默认关闭。开启后允许在隔离容器中运行自定义验证脚本；关闭时仍可使用内置格式验证。",
            )

        with gr.Accordion("📊 状态", open=True):
            status_md = gr.Markdown(value=get_status())
            with gr.Row():
                clear_btn = gr.Button("🗑️ 清空", size="sm", scale=1)
                newtask_btn = gr.Button("📂 新任务", size="sm", scale=1)
            refresh_btn = gr.Button("🔄 刷新", size="sm")

        with gr.Accordion("📥 下载管理", open=True):
            download_md = gr.Markdown(value=get_download_panel())

        with gr.Accordion("📸 最新截图", open=True):
            gr.Markdown(
                "<small style='color:#888;'>开启「自动截图」后每次操作后自动刷新</small>"
            )
            screenshot_img = gr.Image(
                value=None,
                label=None,
                show_label=False,
                interactive=False,
                height=220,
            )

        timer = gr.Timer(value=3)
        timer.tick(fn=get_download_panel, outputs=[download_md])
        timer.tick(fn=get_latest_screenshot, outputs=[screenshot_img])

    with gr.Column():
        chatbot = gr.Chatbot(
            height="80vh", show_label=False, elem_id="chatbox",
            placeholder="👋 你好！我是 GeoNavigator V1.0，输入任务开始吧",
            avatar_images=(USER_AVATAR_PATH, AGENT_AVATAR_PATH)
        )

        with gr.Row(elem_id="input-row"):
            msg = gr.Textbox(
                placeholder="输入任务，如: 下载Natural Earth 1:110m国家边界数据…",
                show_label=False, scale=6, lines=1, autofocus=True,
            )
            send_btn = gr.Button("发送 ➤", variant="primary", scale=1, min_width=90)

        saved_msg = gr.State("")

        model_dropdown.change(fn=do_switch_model, inputs=[model_dropdown], outputs=[status_md, model_msg])
        proxy_apply_btn.click(fn=do_set_proxy, inputs=[proxy_url_input, proxy_enabled_cb], outputs=[status_md, proxy_msg])
        proxy_test_btn.click(fn=do_test_proxy, inputs=[], outputs=[proxy_msg])

        # ★★★ 模块开关绑定 ★★★
        som_toggle.change(fn=do_toggle_som, inputs=[som_toggle], outputs=[status_md])
        sop_toggle.change(fn=do_toggle_sop, inputs=[sop_toggle], outputs=[status_md])
        auto_screenshot_toggle.change(fn=do_toggle_auto_screenshot, inputs=[auto_screenshot_toggle], outputs=[status_md])
        container_toggle.change(fn=do_toggle_container, inputs=[container_toggle], outputs=[status_md])

        send_btn.click(
            fn=user_submit, inputs=[msg, chatbot], outputs=[msg, saved_msg, chatbot]
        ).then(
            fn=chat_process, inputs=[saved_msg, chatbot], outputs=[chatbot, status_md]
        ).then(
            fn=do_refresh, outputs=[status_md, download_md]
        )

        msg.submit(
            fn=user_submit, inputs=[msg, chatbot], outputs=[msg, saved_msg, chatbot]
        ).then(
            fn=chat_process, inputs=[saved_msg, chatbot], outputs=[chatbot, status_md]
        ).then(
            fn=do_refresh, outputs=[status_md, download_md]
        )

        clear_btn.click(fn=do_clear, outputs=[chatbot, status_md, download_md])
        newtask_btn.click(fn=do_newtask, outputs=[status_md, download_md])
        refresh_btn.click(fn=do_refresh, outputs=[status_md, download_md])

# ============== 启动 ==============

if __name__ == "__main__":
    host = os.environ.get("GEOAGENT_UI_HOST", "127.0.0.1")
    port = int(os.environ.get("GEOAGENT_UI_PORT", "7860"))
    demo.queue()
    demo.launch(server_name=host, server_port=port, share=False,
                show_error=True, css=CUSTOM_CSS)