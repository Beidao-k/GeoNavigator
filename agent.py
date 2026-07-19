import os
import json
import asyncio
import traceback
import re
import html
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlparse
from openai import OpenAI, AsyncOpenAI

from tool_schemas import TOOLS_SCHEMA
from tool_executor import ToolExecutor
from sandbox_runtime import SandboxConfig


def extract_reasoning_content(message: Any) -> str:
    """Extract provider-specific reasoning text from OpenAI-compatible objects."""
    if message is None:
        return ""

    def get_value(obj, key):
        if isinstance(obj, dict):
            return obj.get(key)
        value = getattr(obj, key, None)
        if value is not None:
            return value
        extra = getattr(obj, "model_extra", None)
        if isinstance(extra, dict) and key in extra:
            return extra.get(key)
        model_dump = getattr(obj, "model_dump", None)
        if callable(model_dump):
            dumped = model_dump()
            if isinstance(dumped, dict):
                return dumped.get(key)
        return None

    def as_text(value) -> str:
        if isinstance(value, str):
            return value.strip()
        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            return as_text(model_dump())
        if isinstance(value, list):
            parts = [as_text(item) for item in value]
            return "\n".join(part for part in parts if part).strip()
        if isinstance(value, dict):
            for key in ("text", "content", "summary"):
                text = as_text(value.get(key))
                if text:
                    return text
        return ""

    for key in ("reasoning_content", "thinking_content", "reasoning", "thinking"):
        text = as_text(get_value(message, key))
        if text:
            return text
    return ""


def reasoning_request_kwargs(config) -> Dict[str, Any]:
    """Pin deep thinking for Doubao Seed 2.0 instead of relying on API defaults."""
    provider = getattr(config, "provider", "")
    model = getattr(config, "model", "")
    if provider == "doubao" and "seed-2" in model.lower():
        return {"extra_body": {"thinking": {"type": "enabled"}}}
    return {}


# ============== .env 加载 ==============
def _load_env_file():
    for candidate in [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
        os.path.join(os.getcwd(), ".env"),
    ]:
        if os.path.exists(candidate):
            with open(candidate, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k, v = k.strip(), v.strip()
                        if k and v and k not in os.environ:
                            os.environ[k] = v
            return


try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    _load_env_file()


# ============== 模型注册表 (v4.4 — 视觉模型统一) ==============

@dataclass
class ModelProvider:
    name: str
    provider_key: str
    api_key_env: str
    base_url_env: str
    model_env: str
    default_base_url: str
    default_model: str
    supports_vision: bool = False
    supports_tools: bool = True
    max_tokens: int = 4096
    max_context_tokens: int = 120000
    note: str = ""

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")

    @property
    def base_url(self) -> str:
        return os.environ.get(self.base_url_env, self.default_base_url)

    @property
    def model(self) -> str:
        return os.environ.get(self.model_env, self.default_model)

    @property
    def is_configured(self) -> bool:
        key = self.api_key
        placeholder_words = ("your", "here", "xxx", "填入", "替换")
        if not key:
            return False
        return not any(w in key.lower() for w in placeholder_words)


# ★★★ 模型注册表 — 全部使用纯语言模型
MODEL_REGISTRY: Dict[str, ModelProvider] = {
    "deepseek": ModelProvider(
        name="DeepSeek-V3", provider_key="deepseek",
        api_key_env="DEEPSEEK_API_KEY", base_url_env="DEEPSEEK_BASE_URL",
        model_env="DEEPSEEK_MODEL",
        default_base_url="https://api.deepseek.com", default_model="deepseek-chat",
        supports_vision=False, max_context_tokens=131072,
        note="Deepseek-V3",
    ),
    "gpt-4o-mini": ModelProvider(
        name="GPT-4o-mini", provider_key="openai",
        api_key_env="OPENAI_API_KEY", base_url_env="OPENAI_BASE_URL",
        model_env="OPENAI_MODEL",
        default_base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
        supports_vision=False, max_context_tokens=128000,
        note="OpenAI compact general-purpose model",
    ),
    "claude-sonnet-5": ModelProvider(
        name="Claude Sonnet 5 (302.AI)", provider_key="302ai",
        api_key_env="AI302_API_KEY", base_url_env="AI302_BASE_URL",
        model_env="AI302_CLAUDE_SONNET_MODEL",
        default_base_url="https://api.302ai.cn/v1",
        default_model="claude-sonnet-5",
        supports_vision=False, max_context_tokens=1000000,
        note="Claude Sonnet 5 through the 302.AI OpenAI-compatible API",
    ),
    "claude-opus-4.8": ModelProvider(
        name="Claude Opus 4.8 (302.AI)", provider_key="302ai",
        api_key_env="AI302_API_KEY", base_url_env="AI302_BASE_URL",
        model_env="AI302_CLAUDE_OPUS_MODEL",
        default_base_url="https://api.302ai.cn/v1",
        default_model="claude-opus-4-8",
        supports_vision=False, max_context_tokens=1000000,
        note="Claude Opus 4.8 through the 302.AI OpenAI-compatible API",
    ),
    "claude-haiku-4.5": ModelProvider(
        name="Claude Haiku 4.5 (302.AI)", provider_key="302ai",
        api_key_env="AI302_API_KEY", base_url_env="AI302_BASE_URL",
        model_env="AI302_CLAUDE_HAIKU_MODEL",
        default_base_url="https://api.302ai.cn/v1",
        default_model="claude-haiku-4-5-20251001",
        supports_vision=False, max_context_tokens=200000,
        note="Claude Haiku 4.5 through the 302.AI OpenAI-compatible API",
    ),
    "mistral-large-302": ModelProvider(
        name="Mistral Large 2512 (302.AI)", provider_key="302ai",
        api_key_env="AI302_API_KEY", base_url_env="AI302_BASE_URL",
        model_env="AI302_MISTRAL_MODEL",
        default_base_url="https://api.302ai.cn/v1",
        default_model="mistral-large-2512",
        supports_vision=False, max_context_tokens=128000,
        note="Mistral Large 2512 through the 302.AI OpenAI-compatible API",
    ),
    "glm": ModelProvider(
        name="GLM-4-Plus", provider_key="glm",
        api_key_env="GLM_API_KEY", base_url_env="GLM_BASE_URL",
        model_env="GLM_MODEL",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        default_model="glm-4-plus",
        supports_vision=False, max_context_tokens=128000,
        note="智谱清言语言旗舰版",
    ),
    "qwen3-max": ModelProvider(
        name="Qwen-Max", provider_key="qwen",
        api_key_env="QWEN_API_KEY", base_url_env="QWEN_BASE_URL",
        model_env="QWEN_MODEL",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_model="qwen3-max",
        supports_vision=False, max_context_tokens=128000,
        note="千问语言旗舰版",
    ),
    "qwen3.5-plus": ModelProvider(
        name="Qwen3.5-plus", provider_key="qwen3.5",
        api_key_env="QWEN_API_KEY", base_url_env="QWEN_BASE_URL",
        model_env="QWEN35_MODEL",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        default_model="qwen3.5-plus",
        supports_vision=False, max_context_tokens=256000,
        note="通义千问最新 3.5 ",
    ),
    "doubao": ModelProvider(
        name="Doubao-Pro", provider_key="doubao",
        api_key_env="DOUBAO_API_KEY", base_url_env="DOUBAO_BASE_URL",
        model_env="DOUBAO_MODEL",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        default_model="doubao-1-5-pro-32k",
        supports_vision=False, max_context_tokens=32000,
        note="字节豆包语言模型",
    ),
}


def get_available_providers() -> Dict[str, ModelProvider]:
    return {k: v for k, v in MODEL_REGISTRY.items() if v.is_configured}


def get_provider_choices() -> List[str]:
    choices = []
    for key, prov in MODEL_REGISTRY.items():
        status = "✅" if prov.is_configured else "❌"
        vision_tag = "👁️" if prov.supports_vision else "📝"
        choices.append(f"{status} {vision_tag} {prov.name} ({key})")
    return choices


def parse_provider_choice(choice: str) -> str:
    if "(" in choice and ")" in choice:
        return choice.split("(")[-1].rstrip(")")
    return choice.strip().lower()


# ============== 配置 ==============

@dataclass
class AgentConfig:
    provider: str = "deepseek"
    max_tokens: int = 4096
    temperature: float = 1
    download_dir: str = "./downloads"
    workspace_dir: str = "./workspace"
    memory_file: str = "./geonavigator_memory.json"
    max_tool_rounds: int = 40
    stream: bool = True
    proxy_enabled: bool = False
    proxy_url: str = "http://127.0.0.1:7897"
    max_context_tokens: int = 0
    context_reserve_tokens: int = 8000
    container_enabled: bool = False

    @classmethod
    def from_env(cls) -> 'AgentConfig':
        proxy_url = os.environ.get("GEOAGENT_PROXY_URL", "http://127.0.0.1:7897")
        proxy_enabled = os.environ.get("GEOAGENT_PROXY_ENABLED", "false").lower() in ("true", "1", "yes")
        container_enabled = os.environ.get("GEOAGENT_EXEC_MODE", "disabled").strip().lower() == "container"
        return cls(
            provider=os.environ.get("GEOAGENT_DEFAULT_PROVIDER", "glm"),
            max_tokens=int(os.environ.get("GEOAGENT_MAX_TOKENS", "4096")),
            temperature=float(os.environ.get("GEOAGENT_TEMPERATURE", "0.7")),
            download_dir=os.environ.get("GEOAGENT_DOWNLOAD_DIR", "./downloads"),
            workspace_dir=os.environ.get("GEOAGENT_WORKSPACE_DIR", "./workspace"),
            memory_file=os.environ.get("GEOAGENT_MEMORY_FILE", "./geonavigator_memory.json"),
            max_tool_rounds=int(os.environ.get("GEOAGENT_MAX_TOOL_ROUNDS", "40")),
            proxy_enabled=proxy_enabled, proxy_url=proxy_url,
            max_context_tokens=int(os.environ.get("GEOAGENT_MAX_CONTEXT_TOKENS", "0")),
            context_reserve_tokens=int(os.environ.get("GEOAGENT_CONTEXT_RESERVE", "8000")),
            container_enabled=container_enabled,
        )

    @property
    def model_provider(self) -> ModelProvider:
        return MODEL_REGISTRY.get(self.provider, MODEL_REGISTRY["deepseek"])

    @property
    def api_key(self) -> str:
        return self.model_provider.api_key

    @property
    def base_url(self) -> str:
        return self.model_provider.base_url

    @property
    def model(self) -> str:
        return self.model_provider.model

    @property
    def effective_proxy(self) -> Optional[str]:
        if self.proxy_enabled and self.proxy_url and self.proxy_url.strip():
            return self.proxy_url.strip()
        return None

    @property
    def effective_max_context_tokens(self) -> int:
        base = self.max_context_tokens if self.max_context_tokens > 0 else self.model_provider.max_context_tokens
        return max(20000, base - self.context_reserve_tokens - self.max_tokens)


# ============== 系统提示词 (v8.0 — 文本SOP + 空间感知DOM) ==============
SYSTEM_PROMPT = """你是 GeoNavigator，一个专业的地理科学数据智能下载助手。当前时间: {current_time}
当前使用模型: {model_name} ({model_id})

## Tool Call Protocol
- Use native API tool_calls only when calling tools.
- Never print DSML/XML/pseudo tool-call markup in assistant text.
- If a tool is needed, call the tool; if no tool call is possible, summarize without markup.

## 你的能力
1. 搜索和发现地理数据  2. 下载数据文件  3. 浏览器自动化  4. FTP下载
5. 管理本地文件  6. 执行数据处理  7. 记忆管理 (凭证 + SOP)

## ★★★ 浏览器操作规范 (空间感知DOM 纯文本架构)

### 核心工作流
所有浏览器操作通过统一的 `browser` 工具执行:
```
browser(action="navigate", url="...")     → 打开页面
browser(action="snapshot")                → ★ 获取 DOM 元素结构化数据 (空间感知DOM)
browser(action="act", ref="e1", action_type="click")  → 操作元素
```
### ★★★ 空间感知DOM 快照 ★★★
**本系统使用纯文本模式驱动浏览器，不依赖截图或视觉图像。**
每次调用 `browser(action="snapshot")` 时，系统会执行:
1. **DOM 扫描**: 获取所有可交互元素的坐标、属性、ARIA 状态
2. **隐式语义推断**: 从 title/aria-label/svg-icon-class/data-*属性 推断无文字按钮的真实功能
3. **表格语义建立**: 提取同行其他单元格内容和对应列表头
4. **空间拓扑计算**: 以搜索框/登录框等为地标，计算其他元素的相对位置

返回结果包含:
- `elements`: 结构化元素列表 (ref编号、角色、名称、链接、展开状态等)
- `layout_summary`: 页面整体布局概览

{som_fields_section}

### ★ 精准定位决策树
1. **按功能找**: 在 name 中搜索 `[下载]` `[编辑]` `[删除]` 等语义标签
{som_decision_tree}

### Ref 引用规则 (★ 必须遵守)
- ref (如 e1, e2) 在 **click/dblclick/select/drag/navigate/scroll** 后自动失效
- **fill/type/press/hover/focus/check** 不会使 ref 失效
- 失效后必须重新调用 snapshot 获取新的 ref
- **禁止使用 CSS 选择器！只能用 ref**

### Hover 与 动态面板
很多网站的下载按钮是 hover 展开或者是弹窗。如果点击后 URL 没变，可能是弹出了面板：再次调用 snapshot 即可看到面板里的新元素。

{memory_section}

{ablation_section}

## ⚠️ 防空转规范
1. 禁止对同一页面状态重复 snapshot。
2. 连续失败时及时向用户汇报或更换路径。

## ★★★ 搜索操作铁律 (最高优先级！)
在任何网站的搜索框中输入关键词后:
1. **必须** 使用 `act(ref='搜索框ref', action_type='press', key='Enter')` 触发搜索
2. **严禁** 点击搜索框旁边的任何图标、按钮或链接！
3. 原因: 很多网站搜索栏旁边的图标实际上是外部链接(如finddata)，点击后会跳转到其他网站
4. 正确流程: fill(填写) → press Enter(回车) → snapshot(查看结果)

## ★★★ 任务起始检查 (强制执行)
开始新任务时:
1. 用 memory_recall(category="credential") 检查是否有相关网站凭证
2. 如果找到凭证，在登录时直接使用

## ★★★ 凭证存储规范 (强制执行)
当用户提供了任何网站的账号、密码、API Key 等凭证信息时:
1. **立即** 调用 memory_store 存储，category 必须为 "credential"
2. key 格式: "站点域名_credential"，如 "earthdata_credential", "gscloud_credential"
3. value 必须是 JSON 格式: {{"username": "xxx", "password": "yyy"}}
4. description 写明站点全称
5. 存储完成后向用户确认

## ★★★ SOP 操作规范使用说明
当 snapshot 或 navigate 返回结果中包含 `site_operation_guide` 字段时:
- 该字段可能包含两种来源的操作指南:
  1. 【人工专家操作规范】— 由开发者预先编写的权威操作步骤，**必须严格遵循**
  2. 【历史经验操作指南】— 由 LLM 从历史成功操作轨迹自动提炼，**作为重要参考**
- 两种指南共存时，人工专家规范优先级更高
- 实际页面元素可能有变化，需结合当前快照灵活调整
- ★ 当任务成功完成后，系统将自动提炼本次操作轨迹生成/更新历史经验 SOP

[Local Data Validation Policy]
As an Earth science data download agent, you must validate downloaded files before reporting task success.
1. After a download completes, first call `validate_data_file(path="downloaded_filename")` for signature-based format identification and lightweight metadata validation.
   - The tool reads file signatures first and does not rely only on file extensions.
   - Common ESS formats include HDF4, HDF5, NetCDF classic, GeoTIFF/TIFF, ZIP/Shapefile bundles, JSON/GeoJSON, GRIB, GeoPackage, CSV, and TSV.
   - Important: NASA `.hdf` files may be HDF4. Do not treat `h5py` error `file signature not found` as corruption by itself; HDF4 should be opened with `pyhdf` or at least validated by its HDF4 signature.
2. Only when `validate_data_file` does not provide enough task-specific evidence, and the container backend is enabled, should you write `verify_data.py` with `write_file` and run it with `exec`. The `exec` tool never runs commands in the host shell.
   - Current container script validation state: {container_status}. When disabled, do not call `exec`; continue with the built-in validation result.
3. Choose the reader from the detected format: HDF4 -> `pyhdf`, HDF5 -> `h5py`, NetCDF -> `netCDF4`, GeoTIFF -> `rasterio` when available. If reading fails, report the detected format and concrete exception instead of saying the file is simply damaged.
4. Before the final answer, confirm that the file is identifiable, not obviously corrupted, and that key metadata such as time, spatial range, variables, or layers matches the user request when possible.
Now start work.
"""

# ★ 空间感知DOM 字段详解文档 (仅在 som_enabled=True 时注入)
SOM_FIELDS_DOCS = """### ★ 空间感知DOM 字段详解

**基础身份字段**:
- `ref`: 元素唯一编号 (如 e1, e5), 用于 act 操作
- `role`: 元素类型 — link/button/input_text/input_password/dropdown/checkbox/tab/nav_item/clickable_cell 等
- `name`: 元素显示文本, 包含 **隐式语义推断结果**:
  - 无文字的图标按钮会被标注为 `[下载]`/`[编辑]`/`[删除]`/`[查看]` 等
  - **定位技巧**: 当你需要找特定功能按钮时，在 name 中搜索 `[下载]`、`[编辑]` 等方括号标签
- `href`: 链接 URL (仅 link 类型)

**空间位置字段**:
- `position`: "(x,y) 宽x高" — 元素在页面上的像素坐标和尺寸
- `spatial_hint`: **相对拓扑描述** — 如 "位于[搜索框]的右侧"、"位于[用户名输入框]的下方"

**区域层级字段**:
- `context`: 元素所在的 DOM 层级区域链 (从内到外), 如 "form>dialog" 表示弹窗内的表单
  - 可选值: dialog(弹窗)、form(表单)、nav(导航)、header(头部)、footer(底部)、main(主体)、table(表格)、toolbar(工具栏)
  - **定位技巧**: 遇到遮挡弹窗时，优先操作 context 包含 "dialog" 的元素

**表格语义字段**:
- `column`: 该元素所在列的**表头文字** — 如 "操作"、"文件名"、"大小"
- `row_context`: 同行其他单元格的文本, 用 "|" 分隔

**视觉线索字段**:
- `has_bg`: 有醒目背景色 — 通常是 CTA 主操作按钮 (如蓝色的"下载"、"提交"、"登录")
- `visibility`: 元素相对视口的可见性 — visible/above_viewport/below_viewport/partial
"""

# ★ 空间感知DOM 决策树扩展步骤 (仅在 som_enabled=True 时注入)
SOM_DECISION_TREE = """2. **表格锁行**: 用 `row_context` (哪一行的数据) + `column` (哪一列) 精确定位
3. **确认区域**: 用 `context` 判断元素在弹窗/导航/表单中
4. **消歧方位**: 用 `spatial_hint` 判断相对位置关系 ("位于[搜索框]的右侧")
5. **找主按钮**: `has_bg=true` 的通常是页面 CTA 按钮"""


class GeoNavigator:
    """GeoNavigator — 地理科学数据智能下载助手 v8.0
    ★ 文本SOP架构 + 纯语言模型 空间感知DOM
    """

    def __init__(self, config: Optional[AgentConfig] = None):
        self.config = config or AgentConfig.from_env()
        self._validate_config()
        self._init_client()

        self.tool_executor = ToolExecutor(
            download_dir=self.config.download_dir,
            workspace_dir=self.config.workspace_dir,
            memory_file=self.config.memory_file,
            proxy_url=self.config.effective_proxy,
            sandbox_config=SandboxConfig.from_env(),
        )
        self.tool_executor.set_container_enabled(self.config.container_enabled)

        self.messages: List[Dict[str, Any]] = []
        self.reasoning_trace: List[Dict[str, Any]] = []
        self.stats = {"tool_calls": 0, "tokens_used": 0, "downloads": 0, "recovery_events": 0}
        self._ftp_dir_download_completed = False
        self._ftp_dir_download_info = {}
        self._http_small_download = None
        self._current_user_task: str = ""

        self._idle_rounds = 0
        self._recent_tool_calls: List[str] = []
        self._last_browser_url: str = ""
        self._recovery_counts: Dict[str, int] = {}
        self._trusted_domains = self._configured_trusted_domains()
        self._step_budget_warning_sent = False
        self._context_before_trim: str = ""

        # ★ 任务计时统计
        self._task_start_time: Optional[datetime] = None
        self._first_download_time: Optional[datetime] = None

        # ★ 上下文注入去重
        self._last_ctx_fingerprint: str = ""

        # ★ 防止重复持久化
        self._sop_evolved_this_task: bool = False

        # ★ 是否已执行过任务起始记忆检索
        self._memory_prefetch_done: bool = False
        self._browser_static_hint_injected: bool = False

        # ★★★ 三路消融实验开关 ★★★
        self.som_enabled: bool = True      # 空间感知DOM 增强字段
        self.memory_enabled: bool = True   # 凭证与SOP记忆
        self.sop_enabled: bool = True      # SOP 注入
        self.auto_screenshot_enabled: bool = False  # 自动截图 (默认关闭)
        self.container_enabled: bool = self.config.container_enabled

        self._refresh_system_prompt()

    def _validate_config(self):
        provider = self.config.model_provider
        if not provider.is_configured:
            available = get_available_providers()
            if available:
                fallback_key = list(available.keys())[0]
                print(f"⚠️ {provider.name} 未配置，自动切换到 {available[fallback_key].name}")
                self.config.provider = fallback_key
            else:
                raise ValueError("未找到任何已配置的模型 API Key。请编辑 .env 文件。")

    def _init_client(self):
        p = self.config.model_provider
        client_kwargs = {"api_key": p.api_key, "base_url": p.base_url}
        proxy = self.config.effective_proxy
        if proxy:
            try:
                import httpx
                http_client = httpx.Client(proxy=proxy, verify=False)
                async_http_client = httpx.AsyncClient(proxy=proxy, verify=False)
                client_kwargs["http_client"] = http_client
                self.client = OpenAI(**client_kwargs)
                self.async_client = AsyncOpenAI(
                    api_key=p.api_key, base_url=p.base_url,
                    http_client=async_http_client,
                )
                print(f"🤖 模型: {p.name} ({p.model}) → {p.base_url} | 代理: {proxy}")
            except ImportError:
                self.client = OpenAI(api_key=p.api_key, base_url=p.base_url)
                self.async_client = AsyncOpenAI(api_key=p.api_key, base_url=p.base_url)
                print(f"🤖 模型: {p.name} ({p.model}) → {p.base_url} (无代理)")
        else:
            import httpx
            self.client = OpenAI(
                **client_kwargs,
                http_client=httpx.Client(trust_env=False),
            )
            self.async_client = AsyncOpenAI(
                api_key=p.api_key, base_url=p.base_url,
                http_client=httpx.AsyncClient(trust_env=False),
            )
            print(f"🤖 模型: {p.name} ({p.model}) → {p.base_url}")
        budget = self.config.effective_max_context_tokens
        print(f"📊 Token 预算: {budget:,} (模型上限: {p.max_context_tokens:,})")
        print(f"📝 模式: 空间感知DOM 纯语言驱动 (所有模型统一)")

    def set_proxy(self, proxy_url: str, enabled: bool = True) -> Dict[str, Any]:
        old_proxy = self.config.effective_proxy
        self.config.proxy_url = proxy_url.strip() if proxy_url else "http://127.0.0.1:7897"
        self.config.proxy_enabled = enabled
        new_proxy = self.config.effective_proxy
        self._init_client()
        self.tool_executor.set_proxy(new_proxy)
        status = "已启用" if enabled else "已禁用"
        return {
            "success": True, "old_proxy": old_proxy,
            "new_proxy": new_proxy, "enabled": enabled,
            "message": f"🌐 代理{status}" + (f": {new_proxy}" if enabled and new_proxy else ""),
        }

    def get_proxy_info(self) -> Dict[str, Any]:
        return {
            "enabled": self.config.proxy_enabled,
            "url": self.config.proxy_url,
            "effective": self.config.effective_proxy,
        }

    def switch_model(self, provider_key: str) -> Dict[str, Any]:
        if provider_key not in MODEL_REGISTRY:
            return {"success": False, "error": f"未知: {provider_key}", "available": list(MODEL_REGISTRY.keys())}
        provider = MODEL_REGISTRY[provider_key]
        if not provider.is_configured:
            return {"success": False, "error": f"{provider.name} 未配置 API Key ({provider.api_key_env})"}
        old = self.config.provider
        self.config.provider = provider_key
        self._init_client()
        self._refresh_system_prompt()
        return {
            "success": True, "old": old, "new": provider_key,
            "name": provider.name, "model": provider.model,
            "message": f"✅ {MODEL_REGISTRY[old].name} → {provider.name}",
        }

    def get_current_model_info(self) -> Dict[str, Any]:
        p = self.config.model_provider
        return {
            "provider": self.config.provider, "name": p.name,
            "model": p.model, "supports_vision": p.supports_vision,
            "note": p.note,
        }

    def _refresh_system_prompt(self):
        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        provider = self.config.model_provider

        # ★ 记忆段落 — 受 memory_enabled 控制
        memory_section = ""
        if self.memory_enabled:
            cred_summary = self.tool_executor.memory.get_all_credentials_summary()
            if cred_summary:
                memory_section = f"\n## 📋 已存储的长期记忆\n{cred_summary}\n"
            # ★ v8.0: 文本 SOP 摘要
            sop_summary = self.tool_executor.memory.get_sop_summary()
            if sop_summary:
                memory_section += f"\n## 🤖 已存储的文本 SOP 操作指南\n{sop_summary}\n"
        else:
            memory_section = "\n## ⚠️ 凭证与SOP记忆已关闭 (消融实验模式)\n"

        # ★ 消融状态段落
        ablation_parts = []
        if not self.som_enabled:
            ablation_parts.append("空间感知DOM空间字段=OFF (不生成position/context/has_bg等字段)")
        if not self.memory_enabled:
            ablation_parts.append("凭证SOP记忆=OFF (memory_store/recall 不可用)")
        if not self.sop_enabled:
            ablation_parts.append("SOP注入=OFF (不加载人工专家规范和历史经验指南)")

        if ablation_parts:
            ablation_section = (
                "## 🧪 消融实验模式\n"
                "以下模块已关闭:\n"
                + "\n".join(f"  - {p}" for p in ablation_parts)
            )
        else:
            ablation_section = ""

        system_content = SYSTEM_PROMPT.format(
            current_time=current_time, model_name=provider.name,
            model_id=provider.model, memory_section=memory_section,
            ablation_section=ablation_section,
            som_fields_section=SOM_FIELDS_DOCS if self.som_enabled else "",
            som_decision_tree=SOM_DECISION_TREE if self.som_enabled else "",
            container_status="ENABLED" if self.container_enabled else "DISABLED (default)",
        )
        if self.messages and self.messages[0]["role"] == "system":
            self.messages[0]["content"] = system_content
        else:
            self.messages.insert(0, {"role": "system", "content": system_content})

    # ==================== ★★★ 消融开关同步 ★★★ ====================

    def _sync_ablation_to_executor(self):
        """★ 将 Agent 级消融开关同步到 ToolExecutor 和 BrowserManager"""
        self.tool_executor.memory_enabled = self.memory_enabled
        self.tool_executor.sop_enabled = self.sop_enabled
        self.tool_executor.browser.som_enabled = self.som_enabled
        self.tool_executor.browser_router.auto_screenshot_enabled = self.auto_screenshot_enabled
        self.tool_executor.set_container_enabled(self.container_enabled)

    # ==================== ★★★ 任务起始记忆预取 (v4.4 新增) ★★★ ====================

    def set_container_enabled(self, enabled: bool) -> Dict[str, Any]:
        """Enable or disable isolated custom-script validation at runtime."""
        self.container_enabled = bool(enabled)
        self.config.container_enabled = self.container_enabled
        result = self.tool_executor.set_container_enabled(self.container_enabled)
        self._refresh_system_prompt()
        return result

    async def _prefetch_memory_for_task(self, user_message: str):
        """★ v8.0: 任务开始前主动检索凭证和文本SOP"""
        if not self.memory_enabled:
            return
        if self._memory_prefetch_done:
            return

        prefetch_parts = []

        # 检查所有已存储的凭证
        try:
            cred_result = self.tool_executor.memory.recall(category="credential")
            if cred_result.get("count", 0) > 0:
                prefetch_parts.append("## 🔑 已存储的所有凭证:")
                for cred in cred_result["memories"]:
                    key = cred.get("key", "")
                    desc = cred.get("description", "")
                    prefetch_parts.append(f"- {key}: {desc}")
                prefetch_parts.append(
                    "💡 需要登录时，用 memory_recall(key='具体key') 获取完整凭证明文。"
                )
        except Exception as e:
            print(f"⚠️ [记忆预取] 凭证检索失败: {e}")

        # 检查已存储的 SOP
        try:
            sops = self.tool_executor.memory.list_sops()
            if sops:
                prefetch_parts.append("## 🤖 已存储的 SOP 文本指南:")
                for sop in sops[:5]:
                    prefetch_parts.append(
                        f"- [{sop['url_pattern']}] {sop['intent']} (指南{sop['guide_length']}字)"
                    )
        except Exception as e:
            print(f"⚠️ [记忆预取] SOP 检索失败: {e}")

        if prefetch_parts:
            memory_context = "\n".join(prefetch_parts)
            self.messages.append({
                "role": "user",
                "content": (
                    f"[系统自动注入 — 记忆预取结果]\n"
                    f"{memory_context}\n\n"
                    f"💡 以上是已存储的凭证和 SOP。"
                    f"如果有匹配的凭证，登录时直接使用。"
                ),
            })
            self.messages.append({
                "role": "assistant",
                "content": "收到，我已查阅凭证和 SOP 信息。现在开始执行任务。",
            })
            print(f"✅ [记忆预取] 注入了 {len(prefetch_parts)} 条信息")
        else:
            print(f"ℹ️ [记忆预取] 未找到相关记忆")

        self._memory_prefetch_done = True

    def _mark_matched_sop_failed(self, note: str):
        """Record negative runtime feedback for the currently matched distilled experience."""
        if not self.memory_enabled:
            return
        try:
            router = self.tool_executor.browser_router
            if getattr(router, "_sop_matched", False) and getattr(router, "_matched_sop_key", ""):
                self.tool_executor.memory.mark_sop_result(
                    router._matched_sop_key,
                    success=False,
                    note=note,
                )
        except Exception as e:
            print(f"⚠️ [SOP反馈] 失败记录写入异常: {e}")

    # ==================== ★★★ 任务结束处理 (v8.0: 触发文本SOP提炼) ★★★ ====================

    async def _on_task_complete(self):
        """任务结束时触发文本 SOP 提炼引擎"""
        if not self.memory_enabled:
            return
        if self._sop_evolved_this_task:
            return

        # ★★★ v8.0: 触发文本 SOP 提炼引擎 ★★★
        try:
            await self._auto_evolve_sop()
        except Exception as e:
            print(f"⚠️ [SOP提炼] 引擎异常 (不影响核心功能): {e}")

        self._sop_evolved_this_task = True
        self._refresh_system_prompt()

    # ==================== ★★★ v8.0 Innovation: 文本 SOP 提炼引擎 ★★★ ====================

    async def _auto_evolve_sop(self):
        """
        文本 SOP 提炼核心引擎。

        触发条件 (任一):
          1. 没有匹配到任何 SOP，Agent 从零开始手动操作并成功完成任务
          2. 有旧 SOP 但 Agent 走了不同的操作路径并成功完成任务

        机制:
          1. 从 ShortTermMemory 导出本次成功的 UI 点击流 (action trace)
          2. 通过 LLM 将点击流提炼为**自然语言操作指南** (而非可回放的操作序列)
          3. 自动写入记忆库 (覆盖旧版 SOP 或创建新 SOP)
          4. 下次访问该网站时, 指南文本将作为参考提示注入给 LLM
        """
        if not self.memory_enabled:
            return

        router = self.tool_executor.browser_router

        # 判断是否需要提炼
        need_distill = False
        distill_reason = ""

        # 情况1: 没有匹配到 SOP，首次成功操作
        if not router._sop_matched and router._sop_match_reason == "no_sop_found":
            need_distill = True
            distill_reason = "无现有SOP，首次成功操作"
        # 情况2: 有旧 SOP 但本次操作涉及足够多的步骤(说明走了新路径)
        elif router._sop_matched:
            need_distill = True
            distill_reason = "有历史 SOP，更新为最新成功路径"

        if not need_distill:
            return

        # 检查是否有足够的操作记录
        short_mem = self.tool_executor.short_memory
        trace = short_mem.export_action_trace(
            since_timestamp=router._navigate_timestamp
        )
        if len(trace) < 2:
            print(f"ℹ️ [SOP提炼] 操作记录不足 ({len(trace)} 条), 跳过")
            return

        # 检查是否有下载成功 (作为任务成功的证据)
        downloads = [t for t in trace if t.get("type") == "download_completed"]
        navigates = [t for t in trace if t.get("type") == "navigate"]
        actions = [t for t in trace if t.get("type") == "act"]

        if not downloads:
            self._mark_matched_sop_failed(
                "task ended without a completed download; skip trajectory distillation"
            )
            print(f"ℹ️ [SOP提炼] 未检测到下载完成事件, 跳过经验提炼")
            return

        if router._sop_matched and getattr(router, "_matched_sop_key", ""):
            self.tool_executor.memory.mark_sop_result(
                router._matched_sop_key,
                success=True,
                note="task completed with matched SOP",
            )


        # 确定目标 URL pattern
        target_url = router._sop_target_url or ""
        if not target_url and navigates:
            target_url = navigates[0].get("url", "")
        if not target_url:
            print(f"⚠️ [SOP提炼] 无法确定目标 URL, 跳过")
            return

        print(f"\n{'='*60}")
        print(f"📝 [SOP提炼引擎] 启动! 原因: {distill_reason}")
        print(f"   目标URL: {target_url}")
        print(f"   操作记录: {len(trace)} 条 (导航{len(navigates)} + 操作{len(actions)} + 下载{len(downloads)})")

        # ★ BUG FIX (v8.1): 将 trace 截取上限从 30 提升到 80，
        # 避免任务步骤较多时后半段（搜索/下载）被截断，导致只提炼到登录片段。
        trace_text = json.dumps(trace[:80], ensure_ascii=False, indent=2)

        try:
            new_sop = await self._distill_trace_to_text_sop(trace_text, target_url)
            if new_sop:
                # 写入记忆库
                result = self.tool_executor.memory.store_sop(
                    url_pattern=new_sop.get("url_pattern", ""),
                    intent=new_sop.get("intent", "自动提炼的操作指南"),
                    guide_text=new_sop.get("guide_text", ""),
                    source="auto_distill",
                )
                print(f"✨ [SOP提炼] 成功! "
                      f"新指南: {new_sop.get('intent', '?')} "
                      f"({len(new_sop.get('guide_text', ''))} 字)")
                print(f"   key: {result.get('key', '?')}")
            else:
                print(f"⚠️ [SOP提炼] LLM 提炼失败, 未生成有效指南")
        except Exception as e:
            print(f"⚠️ [SOP提炼] 异常: {e}")

        print(f"{'='*60}\n")

    async def _distill_trace_to_text_sop(self, trace_text: str,
                                     target_url: str) -> Optional[Dict[str, Any]]:
        """
        调用 LLM 将原始 UI 点击流提炼为自然语言操作指南。
        不再生成可回放的 skill_sequence JSON，而是生成人类可读的文本 SOP。
        """
        from urllib.parse import urlparse
        domain = urlparse(target_url).netloc or target_url

        prompt = f"""你是一个操作指南提炼专家。请将以下 Agent 在网站上的浏览器操作轨迹，提炼为一份从任务起点到目标完成的完整自然语言操作指南。

🚨【硬性要求】：
1. 输出必须是且仅是一个 JSON 对象，不允许任何额外文字或 Markdown 代码围栏。
2. guide_text 必须是自然语言描述的操作步骤，不是代码或 JSON 操作序列。
3. 敏感信息替换为占位符: 用户名→{{USERNAME}}, 密码→{{PASSWORD}}, 搜索关键词→{{SEARCH_TERM}}
4. 只保留关键的、可复用的操作步骤，跳过无意义的重复操作。
5. 步骤描述要具体到页面元素的名称/类型，便于 LLM 下次操作时对照。
6. url_pattern 使用通配符格式，如 "{domain}/*"
7. ★ guide_text 必须覆盖完整任务流程：从打开网站开始，依次涵盖登录、搜索/导航、
   定位目标数据、触发下载等所有关键阶段，不能只描述某一个中间环节。
   若轨迹中某阶段信息不足，可在注意事项中说明，但不得省略已有的阶段。

【输出格式】:
{{
  "url_pattern": "{domain}/*",
  "intent": "一句话描述操作目的（含登录+数据下载的完整描述）",
  "guide_text": "步骤1: 打开页面后，找到xxx按钮并点击。\\n步骤2: 在弹出的登录表单中，填写用户名({{USERNAME}})和密码({{PASSWORD}})。\\n步骤3: 点击'登录'按钮等待页面跳转。\\n步骤4: 在数据列表页面，找到目标文件对应的'下载'链接并点击。\\n注意事项: 该网站登录后会弹出cookie确认弹窗，需要先关闭。"
}}

guide_text 要求:
- 每个步骤用 "步骤N:" 开头
- 描述要提到具体的元素名称、角色(按钮/链接/输入框)和位置关系
- 包含可能遇到的弹窗、验证码等特殊情况的处理建议
- 最后可加"注意事项:"描述容易踩的坑

【原始操作轨迹】:
{trace_text[:6000]}

请直接输出 JSON:"""

        try:
            from openai import AsyncOpenAI
            api_key = self.config.api_key
            base_url = self.config.base_url
            model_name = self.config.model

            if not api_key:
                print("⚠️ [SOP提炼] 无可用 API Key, 跳过")
                return None

            client = AsyncOpenAI(api_key=api_key, base_url=base_url)
            response = await client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "你是一个 JSON 生成器。只输出合法 JSON，不输出任何其他内容。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0,
                max_tokens=2000,
            )
            raw_output = response.choices[0].message.content.strip()

            # 清理 Markdown 围栏
            if raw_output.startswith("```"):
                raw_output = re.sub(r'^```(?:json)?\s*', '', raw_output)
                raw_output = re.sub(r'\s*```$', '', raw_output)

            parsed = json.loads(raw_output)
            if not isinstance(parsed, dict) or "guide_text" not in parsed:
                return None
            if not isinstance(parsed["guide_text"], str) or len(parsed["guide_text"]) < 10:
                return None

            print(f"📝 [SOP提炼] LLM 提炼成功: {len(parsed['guide_text'])} 字操作指南")
            return parsed

        except json.JSONDecodeError as e:
            print(f"⚠️ [SOP提炼] LLM 输出非法 JSON: {e}")
            return None
        except Exception as e:
            print(f"⚠️ [SOP提炼] LLM 调用失败: {e}")
            return None

    def _on_task_complete_sync(self):
        """同步版本的任务结束处理 (文本SOP提炼仅在异步 chat 结束时触发)"""
        pass

    def reset(self):
        try:
            self._on_task_complete_sync()
        except Exception as e:
            print(f"⚠️ [任务结束] 处理失败: {e}")
        self._print_task_stats()
        self.messages = []
        self.reasoning_trace = []
        self.stats = {"tool_calls": 0, "tokens_used": 0, "downloads": 0, "recovery_events": 0}
        self.tool_executor.short_memory.clear()
        self._ftp_dir_download_completed = False
        self._ftp_dir_download_info = {}
        self._http_small_download = None
        self._current_user_task = ""
        self._idle_rounds = 0
        self._recent_tool_calls = []
        self._last_browser_url = ""
        self._recovery_counts = {}
        self._trusted_domains = self._configured_trusted_domains()
        self._step_budget_warning_sent = False
        self.tool_executor.browser._page_state_signatures.clear()
        self._task_start_time = None
        self._first_download_time = None
        self._last_ctx_fingerprint = ""
        self._sop_evolved_this_task = False
        self._memory_prefetch_done = False  # ★ 重置预取标记
        self._browser_static_hint_injected = False
        # ★ v8.0: 重置 SOP 状态追踪
        router = self.tool_executor.browser_router
        router._sop_matched = False
        router._sop_target_url = ""
        router._sop_match_reason = ""
        router._matched_sop_key = ""
        router._navigate_timestamp = ""
        router._last_context_injection_key = ""
        router._last_context_injection_signature = ""
        self._refresh_system_prompt()

    def start_new_task(self, description: str = ""):
        self._current_user_task = description
        self.reasoning_trace = []
        self._idle_rounds = 0
        self._recent_tool_calls = []
        self._last_browser_url = ""
        self._recovery_counts = {}
        self._trusted_domains = self._configured_trusted_domains()
        self._step_budget_warning_sent = False
        self.tool_executor.browser._page_state_signatures.clear()
        self._sop_evolved_this_task = False
        self._memory_prefetch_done = False  # ★ 新任务重置预取
        self._browser_static_hint_injected = False
        router = self.tool_executor.browser_router
        router._last_context_injection_key = ""
        router._last_context_injection_signature = ""
        router._matched_sop_key = ""
        return self.tool_executor.task_manager.start_new_task(description)

    def _record_reasoning(self, content: str):
        """Record model reasoning for UI display without reinjecting it into context."""
        content = (content or "").strip()
        if not content:
            return
        self.reasoning_trace.append({
            "timestamp": datetime.now().isoformat(),
            "provider": self.config.provider,
            "model": self.config.model,
            "content": content,
        })
        self.reasoning_trace = self.reasoning_trace[-200:]

    async def close(self):
        await self._on_task_complete()
        await self.tool_executor.close()

    # ==================== Token 管理 ====================

    def _estimate_message_tokens(self, msg: Dict[str, Any]) -> int:
        total = 4
        content = msg.get("content", "")
        if isinstance(content, str):
            total += max(1, len(content) // 3)
        elif isinstance(content, list):
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text":
                    total += max(1, len(item.get("text", "")) // 3)
                elif item.get("type") == "image_url":
                    url_data = item.get("image_url", {}).get("url", "")
                    if url_data.startswith("data:"):
                        b64_part = url_data.split(",", 1)[-1] if "," in url_data else url_data
                        total += max(1000, len(b64_part) // 4)
                    else:
                        total += 100
        if msg.get("tool_calls"):
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                total += len(fn.get("name", "")) // 4 + 10
                total += len(fn.get("arguments", "")) // 3
        return total

    def _estimate_total_tokens(self) -> int:
        return sum(self._estimate_message_tokens(m) for m in self.messages)

    def _purge_old_images(self, keep_last_n: int = 1):
        image_msg_indices = []
        for i, msg in enumerate(self.messages):
            content = msg.get("content")
            if isinstance(content, list) and any(
                    isinstance(item, dict) and item.get("type") == "image_url"
                    for item in content
            ):
                image_msg_indices.append(i)

        if len(image_msg_indices) <= keep_last_n:
            return

        to_clean = image_msg_indices[:-keep_last_n] if keep_last_n > 0 else image_msg_indices
        for idx in to_clean:
            content = self.messages[idx].get("content", [])
            if isinstance(content, list):
                text_parts = []
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text":
                            text_parts.append(item.get("text", ""))
                        elif item.get("type") == "image_url":
                            text_parts.append("[旧截图已清理，以节省Token]")
                    elif isinstance(item, str):
                        text_parts.append(item)
                self.messages[idx]["content"] = "\n".join(text_parts)

    def _compress_old_tool_results(self, keep_recent_n: int = 6):
        tool_indices = [i for i, m in enumerate(self.messages) if m.get("role") == "tool"]
        if len(tool_indices) <= keep_recent_n:
            return
        for idx in tool_indices[:-keep_recent_n]:
            content = self.messages[idx].get("content", "")
            if len(content) <= 500:
                continue
            try:
                d = json.loads(content)
                compressed = {"success": d.get("success", True), "_compressed": True}
                for key in ("message", "error", "url", "title", "filename", "total_count"):
                    if key in d:
                        val = d[key]
                        compressed[key] = val[:150] if isinstance(val, str) else val
                self.messages[idx]["content"] = json.dumps(compressed, ensure_ascii=False)
            except Exception:
                self.messages[idx]["content"] = content[:300] + "...[已压缩]"

    def _slim_result(self, res: str) -> str:
        if len(res) > 20000:
            try:
                json.loads(res)
            except Exception:
                return res[:5000] + "\n...[截断]"
        try:
            d = json.loads(res)
            changed = False

            if "elements" in d and isinstance(d["elements"], dict):
                elements = d["elements"]

                # ★ 改进：高优先级交互元素智能提取
                high_priority = {}
                normal_priority = {}
                # 你可以根据 GeoAgent 的需求随时扩充这里的关键字
                keywords = ["下载", "download", "登录", "login", "确定", "提交", "submit", "搜索", "search", "下一页",
                            "next"]

                for ref, info in elements.items():
                    name_str = str(info.get("name", "")).lower()
                    role_str = str(info.get("role", "")).lower()

                    # 如果元素名称中包含关键字，或者是重要输入框，判定为高优
                    if any(kw in name_str for kw in keywords) or role_str in ["textbox", "searchbox"]:
                        high_priority[ref] = info
                    else:
                        normal_priority[ref] = info

                # 合并元素：优先放高优先级，再放普通的，总数限制放宽到 150
                MAX_ELEMENTS = 150
                sorted_elements = list(high_priority.items()) + list(normal_priority.items())

                slimmed = {}
                for ref, info in sorted_elements[:MAX_ELEMENTS]:
                    slim = {"role": info.get("role", "?")}
                    name = info.get("name", "")
                    if name:
                        slim["name"] = name[:50]
                    if info.get("href"):
                        slim["href"] = info["href"][:80]
                    if info.get("input_type"):
                        slim["input_type"] = info["input_type"]
                    if info.get("disabled"):
                        slim["disabled"] = True
                    # ★★★ 空间感知DOM增强字段 — 全部受 som_enabled 控制 ★★★
                    if self.som_enabled:
                        if info.get("row_context"):
                            slim["row_context"] = info["row_context"][:120]
                        if info.get("column"):
                            slim["column"] = info["column"]
                        if info.get("position"):
                            slim["position"] = info["position"]
                        if info.get("context"):
                            slim["context"] = info["context"]
                        if info.get("has_bg"):
                            slim["has_bg"] = True
                        if info.get("visibility") and info["visibility"] != "visible":
                            slim["visibility"] = info["visibility"]
                        if info.get("spatial_hint"):
                            slim["spatial_hint"] = info["spatial_hint"]
                    slimmed[ref] = slim

                if len(elements) != len(slimmed) or any(
                        len(json.dumps(v)) > 200 for v in elements.values()
                ):
                    d["elements"] = slimmed
                    if len(elements) > MAX_ELEMENTS:
                        d[
                            "_note"] = f"[共{len(elements)}个元素，为节省Token已开启智能截断，高优保留了'下载/登录'等关键交互元素，仅展示前{MAX_ELEMENTS}个]"
                    changed = True

            for key in ("content", "text", "html", "results", "items", "stdout", "stderr"):
                if key not in d:
                    continue
                val = d[key]
                if isinstance(val, list) and len(val) > 10:
                    d[key] = val[:10] + [{"_note": f"[已省略 {len(val) - 10} 项]"}]
                    changed = True
                elif isinstance(val, str) and len(val) > 1500:
                    d[key] = val[:1500] + f"...[省略 {len(val) - 1500} 字符]"
                    changed = True

            for key in ("screenshot_data", "image_data", "raw_html",
                        "raw_screenshot_path", "type_counts", "screenshot_path"):
                if key in d:
                    del d[key]
                    changed = True



            result = json.dumps(d, ensure_ascii=False) if changed else res
            if len(result) > 10000:
                return result[:10000] + "\n...[截断]"
            return result
        except Exception:
            return res[:5000] if len(res) > 5000 else res

    def _drop_historical_dom_results(self):
        """Keep only the newest DOM-bearing tool result in conversation history."""
        latest_dom_kept = False
        for msg in reversed(self.messages):
            if msg.get("role") != "tool":
                continue
            content = msg.get("content", "")
            if not isinstance(content, str):
                continue
            try:
                data = json.loads(content)
            except Exception:
                continue
            if not isinstance(data, dict) or "elements" not in data:
                continue
            if not latest_dom_kept:
                latest_dom_kept = True
                continue
            element_count = data.get("total_count")
            if element_count is None and isinstance(data.get("elements"), dict):
                element_count = len(data["elements"])
            compact = {
                "success": data.get("success", True),
                "_dom_pruned": True,
                "message": "Historical DOM removed; only the latest snapshot keeps elements.",
                "url": data.get("url", ""),
                "title": data.get("title", ""),
                "total_count": element_count or 0,
            }
            if data.get("login_form_detected"):
                compact["login_form_detected"] = True
            if data.get("focus_mode"):
                compact["focus_mode"] = True
                compact["focus_selector"] = data.get("focus_selector", "")
            msg["content"] = json.dumps(compact, ensure_ascii=False)

    def _build_browser_followup_message(self, current_url: str) -> str:
        """Build the short browser follow-up message; static field docs appear once."""
        text_inject = (
            f"[System] Browser action finished.\nCurrent URL: {current_url}\n"
            f"Use the latest browser tool result elements to judge page state."
        )
        if not self._browser_static_hint_injected:
            if self.som_enabled:
                text_inject += (
                    "\nOne-time note: elements may include position/context/has_bg/"
                    "layout_summary Spatial-Aware DOM fields. This fixed field "
                    "explanation will not be repeated."
                )
            text_inject += "\nIf a click does not navigate, take another snapshot to inspect any panel or dialog."
            self._browser_static_hint_injected = True
        if self._pending_text_injection:
            text_inject += f"\n\n[Important reference]\n{self._pending_text_injection}"
        return text_inject

    def _extract_text_tool_calls(self, content: str):
        """Convert model-emitted DSML/text tool markup into real tool calls."""
        if not content or "invoke name=" not in content:
            return content, []

        allowed = {
            item.get("function", {}).get("name", "")
            for item in TOOLS_SCHEMA
            if item.get("type") == "function"
        }
        calls = []
        invoke_re = re.compile(
            r'<[^>]*?invoke\s+name=["\']([^"\']+)["\'][^>]*>(.*?)</[^>]*?invoke\s*>',
            re.IGNORECASE | re.DOTALL,
        )
        param_re = re.compile(
            r'<[^>]*?parameter\s+name=["\']([^"\']+)["\'][^>]*>(.*?)</[^>]*?parameter\s*>',
            re.IGNORECASE | re.DOTALL,
        )

        for idx, match in enumerate(invoke_re.finditer(content)):
            name = match.group(1).strip()
            if name not in allowed:
                continue
            body = match.group(2)
            args = {}
            for pm in param_re.finditer(body):
                key = pm.group(1).strip()
                val = html.unescape(pm.group(2)).strip()
                if key == "timeout":
                    try:
                        val = int(val)
                    except Exception:
                        pass
                args[key] = val
            calls.append({
                "id": f"call_text_{int(datetime.now().timestamp() * 1000)}_{idx}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(args, ensure_ascii=False),
                },
            })

        if not calls:
            return content, []

        cleaned = re.sub(
            r'<[^>]*?tool_calls[^>]*>.*?</[^>]*?tool_calls\s*>' ,
            '',
            content,
            flags=re.IGNORECASE | re.DOTALL,
        )
        cleaned = invoke_re.sub('', cleaned)
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
        return cleaned, calls

    def _trim_messages_safely(self):
        if len(self.messages) <= 5:
            return
        max_tokens = self.config.effective_max_context_tokens
        self._purge_old_images(keep_last_n=1)
        if self._estimate_total_tokens() <= max_tokens:
            return
        self._compress_old_tool_results(keep_recent_n=6)
        if self._estimate_total_tokens() <= max_tokens:
            return
        self._compress_old_tool_results(keep_recent_n=3)
        if self._estimate_total_tokens() <= max_tokens:
            return
        system_msg = self.messages[0]
        rest = self.messages[1:]
        budget = max_tokens - self._estimate_message_tokens(system_msg)
        kept = []
        running_sum = 0
        for msg in reversed(rest):
            msg_tokens = self._estimate_message_tokens(msg)
            if running_sum + msg_tokens > budget and len(kept) >= 8:
                if kept and kept[0].get("role") == "tool":
                    kept.insert(0, msg)
                    running_sum += msg_tokens
                    continue
                break
            kept.insert(0, msg)
            running_sum += msg_tokens
        deleted_count = len(rest) - len(kept)
        self.messages = [system_msg] + kept
        if deleted_count > 5:
            recovery = self._build_context_recovery_prompt()
            self.messages.insert(1, {"role": "user", "content": recovery})
        if self._estimate_total_tokens() > max_tokens:
            self.messages = [system_msg] + self.messages[-8:]
            while len(self.messages) > 2 and self.messages[1].get("role") == "tool":
                self.messages.pop(1)

    def _build_context_recovery_prompt(self) -> str:
        parts = ["[系统提示: 历史消息已精简，以下是关键上下文]"]
        if self._current_user_task:
            parts.append(f"当前任务: {self._current_user_task[:150]}")
        if self._last_browser_url:
            parts.append(f"当前浏览器页面: {self._last_browser_url}")
        ctx = self.tool_executor.short_memory.get_context_summary()
        if ctx and ctx != "（暂无上下文）":
            parts.append(f"会话摘要: {ctx}")
        parts.append("请继续完成任务，不要重复已完成的步骤。")
        return "\n".join(parts)

    # ==================== 任务统计 ====================

    def _print_task_stats(self):
        if not self._task_start_time:
            return
        now = datetime.now()
        total_seconds = (now - self._task_start_time).total_seconds()

        total_tokens = self.stats.get("tokens_used", 0)
        est_tokens = self._estimate_total_tokens()

        time_to_download = "未下载"
        if self._first_download_time and self._task_start_time:
            dl_seconds = (self._first_download_time - self._task_start_time).total_seconds()
            time_to_download = f"{dl_seconds:.1f}s"

        print(f"\n{'=' * 60}")
        print(f"📊 [任务统计]")
        print(f"  🤖 模型: {self.config.model_provider.name} ({self.config.model_provider.model})")
        print(f"  ⏱️  总耗时: {total_seconds:.1f}s")
        print(f"  🎯 到首次下载: {time_to_download}")
        print(f"  📝 API 消耗 Token: {total_tokens:,}")
        print(f"  📊 当前上下文 Token (估算): {est_tokens:,}")
        print(f"  🔧 工具调用: {self.stats.get('tool_calls', 0)} 次")
        print(f"  📥 下载文件: {self.stats.get('downloads', 0)} 个")
        if self._current_user_task:
            print(f"  📋 任务: {self._current_user_task[:80]}")
        ablation = []
        if not self.som_enabled: ablation.append("空间感知DOM=OFF")
        if not self.memory_enabled: ablation.append("凭证SOP=OFF")
        if not self.sop_enabled: ablation.append("SOP=OFF")
        if ablation:
            print(f"  🧪 消融: {', '.join(ablation)}")

    # ==================== 执行监测与恢复 ====================

    @staticmethod
    def _domain_from_url(url: str) -> str:
        try:
            return (urlparse(url or "").hostname or "").lower().strip(".")
        except Exception:
            return ""

    @staticmethod
    def _configured_trusted_domains() -> set:
        configured = os.environ.get(
            "GEOAGENT_TRUSTED_NAVIGATION_DOMAINS", "nasa.gov"
        )
        return {
            item.strip().lower().strip(".")
            for item in configured.split(",")
            if item.strip()
        }

    def _is_trusted_domain(self, domain: str) -> bool:
        domain = (domain or "").lower().strip(".")
        if not domain:
            return False
        return any(
            domain == trusted
            or domain.endswith("." + trusted)
            or trusted.endswith("." + domain)
            for trusted in self._trusted_domains
        )

    @staticmethod
    def _add_diagnostic(data: Dict[str, Any], code: str, message: str,
                        recoverable: bool = True):
        diagnostics = data.setdefault("diagnostics", [])
        if any(item.get("code") == code for item in diagnostics if isinstance(item, dict)):
            return
        diagnostics.append({
            "code": code,
            "message": message,
            "recoverable": recoverable,
        })

    async def _monitor_and_recover(self, tool_name: str, arguments: Dict[str, Any],
                                   result: str) -> str:
        """Diagnose tool outcomes and perform bounded browser recovery."""
        if tool_name != "browser":
            return result

        try:
            data = json.loads(result)
        except Exception:
            return result
        if not isinstance(data, dict):
            return result

        arguments = arguments or {}
        action = arguments.get("action", "")
        requested_domain = self._domain_from_url(arguments.get("url", ""))
        result_domain = self._domain_from_url(data.get("url", ""))

        if action == "navigate":
            if requested_domain:
                self._trusted_domains.add(requested_domain)
            if result_domain:
                self._trusted_domains.add(result_domain)

        error = str(data.get("error", ""))
        error_lower = error.lower()
        if not data.get("success", True):
            if "ref" in error_lower and (
                "snapshot" in error_lower or "过期" in error or "不存在" in error
            ):
                self._add_diagnostic(
                    data, "STALE_REF",
                    "The element reference is stale; refresh the page snapshot before retrying."
                )
            elif any(token in error_lower for token in (
                "err_connection", "err_timed_out", "navigation failed",
                "timeout", "network", "连接",
            )):
                self._add_diagnostic(
                    data, "NETWORK_FAILURE",
                    "The browser operation failed after the built-in network retry.",
                )
            else:
                self._add_diagnostic(
                    data, "ACTION_FAILED", "The browser action failed."
                )

        message = str(data.get("message", ""))
        if "未检测到下载启动" in message or "download did not start" in message.lower():
            self._add_diagnostic(
                data, "DOWNLOAD_NOT_TRIGGERED",
                "A download-like page opened, but no browser download event was captured."
            )

        if data.get("cross_domain_navigation"):
            destination = str(data.get("to_domain") or result_domain)
            if destination and not self._is_trusted_domain(destination):
                self._add_diagnostic(
                    data, "UNEXPECTED_DOMAIN",
                    f"The action navigated to an untrusted domain: {destination}."
                )

        diagnostics = [
            item for item in data.get("diagnostics", [])
            if isinstance(item, dict) and item.get("code")
        ]
        codes = {item["code"] for item in diagnostics}
        recovery_code = next(
            (code for code in (
                "STALE_REF", "UNEXPECTED_DOMAIN", "VALUE_MISMATCH",
                "DOWNLOAD_NOT_TRIGGERED", "NO_STATE_CHANGE", "ACTION_FAILED",
            ) if code in codes),
            None,
        )
        if not recovery_code:
            if "NETWORK_FAILURE" in codes:
                data["recovery_instruction"] = (
                    "Check connectivity or proxy state before issuing a new navigation."
                )
            return json.dumps(data, ensure_ascii=False, indent=2)

        attempt = self._recovery_counts.get(recovery_code, 0) + 1
        self._recovery_counts[recovery_code] = attempt
        if attempt > 2:
            data["recovery"] = {
                "code": recovery_code,
                "status": "exhausted",
                "attempt": attempt - 1,
                "instruction": (
                    "Automatic recovery is exhausted. Replan with a different "
                    "interaction path or report the blocking state."
                ),
            }
            return json.dumps(data, ensure_ascii=False, indent=2)

        recovery = {
            "code": recovery_code,
            "attempt": attempt,
            "status": "observed",
        }

        if recovery_code == "UNEXPECTED_DOMAIN" and data.get("external_link"):
            back_raw = await self.tool_executor.execute_tool(
                "browser", {"action": "back"}
            )
            try:
                back_data = json.loads(back_raw)
            except Exception:
                back_data = {"success": False, "error": back_raw[:300]}
            recovery["back"] = {
                "success": bool(back_data.get("success")),
                "url": back_data.get("url", ""),
                "error": back_data.get("error", ""),
            }
            if back_data.get("success"):
                data["recovered_to_safe_state"] = True
                recovery["status"] = "returned_to_previous_page"
        elif recovery_code == "UNEXPECTED_DOMAIN":
            recovery["status"] = "confirmation_required"
            recovery["instruction"] = (
                "The destination may be a legitimate authentication domain. "
                "Confirm its relevance before continuing."
            )
            data["recovery"] = recovery
            self.stats["recovery_events"] = self.stats.get("recovery_events", 0) + 1
            return json.dumps(data, ensure_ascii=False, indent=2)

        snapshot_raw = await self.tool_executor.execute_tool(
            "browser", {"action": "snapshot"}
        )
        try:
            snapshot = json.loads(snapshot_raw)
        except Exception:
            snapshot = {"success": False, "error": snapshot_raw[:300]}

        recovery["snapshot_success"] = bool(snapshot.get("success"))
        if snapshot.get("success"):
            for key in (
                "elements", "total_count", "type_counts", "url", "title",
                "login_form_detected", "layout_summary", "interaction_hints",
                "site_operation_guide", "stored_credentials_found",
                "login_hint", "credentials_hint",
                "_hint",
            ):
                if key in snapshot:
                    data[key] = snapshot[key]
            self._last_browser_url = snapshot.get("url", self._last_browser_url)
            recovery["snapshot_state_signature"] = snapshot.get(
                "state_signature", ""
            )
            recovery["snapshot_state_changed"] = snapshot.get(
                "state_changed", False
            )
            recovery["status"] = (
                recovery["status"]
                if recovery["status"] == "returned_to_previous_page"
                else "fresh_snapshot_captured"
            )
            recovery["instruction"] = (
                "Use only the fresh element references in this result and choose "
                "a different action if the page state is unchanged."
            )
        else:
            recovery["status"] = "snapshot_failed"
            recovery["error"] = snapshot.get("error", "")

        data["recovery"] = recovery
        self.stats["recovery_events"] = self.stats.get("recovery_events", 0) + 1
        return json.dumps(data, ensure_ascii=False, indent=2)

    # ==================== 防空转 ====================

    def _make_tool_signature(self, tool_name: str, args: Dict[str, Any]) -> str:
        key_args = {}
        for k, v in args.items():
            if k in ("timeout", "wait_after", "smooth", "max_results"):
                continue
            key_args[k] = str(v)[:80] if isinstance(v, str) else v
        return f"{tool_name}:{json.dumps(key_args, sort_keys=True, ensure_ascii=False)[:120]}"

    def _detect_loop(self, collected_tool_calls: List[Dict]) -> Optional[str]:
        current_sigs = []
        for tc in collected_tool_calls:
            tn = tc.get("function", {}).get("name", "")
            try:
                ta = json.loads(tc["function"]["arguments"])
            except Exception:
                ta = {}
            current_sigs.append(self._make_tool_signature(tn, ta))
        current_key = "|".join(sorted(current_sigs))
        self._recent_tool_calls.append(current_key)
        if len(self._recent_tool_calls) > 8:
            self._recent_tool_calls = self._recent_tool_calls[-8:]
        if len(self._recent_tool_calls) >= 3:
            last3 = self._recent_tool_calls[-3:]
            if last3[0] == last3[1] == last3[2] and last3[0]:
                return "[执行诊断: LOOP_DETECTED] 检测到连续3轮相同工具调用，请根据最新页面状态重新规划。"
        if self._idle_rounds >= 5:
            return f"[执行诊断: NO_PROGRESS] 已连续 {self._idle_rounds} 轮无可验证进展，请改变策略或报告阻塞原因。"
        if len(self._recent_tool_calls) >= 4:
            last4 = self._recent_tool_calls[-4:]
            if all("snapshot" in sig for sig in last4):
                return "[执行诊断: SNAPSHOT_LOOP] 连续4轮页面快照未形成有效操作，请根据最新快照重新规划。"
        return None

    def _check_progress(self, tool_name: str, result: str, arguments: Dict = None):
        """Update no-progress counters from observable state changes only."""
        has_progress = False
        arguments = arguments or {}
        try:
            data = json.loads(result)
            diagnostics = data.get("diagnostics", [])
            diagnostic_codes = {
                item.get("code")
                for item in diagnostics
                if isinstance(item, dict) and item.get("code")
            }

            if not data.get("success", True):
                recovery_status = (
                    data.get("recovery", {}).get("status")
                    if isinstance(data.get("recovery"), dict)
                    else ""
                )
                recoverable = (
                    recovery_status != "exhausted"
                    and bool(diagnostic_codes & {
                        "STALE_REF", "NO_STATE_CHANGE", "VALUE_MISMATCH",
                        "DOWNLOAD_NOT_TRIGGERED", "UNEXPECTED_DOMAIN",
                        "ACTION_FAILED",
                    })
                )
                if tool_name == "browser" and not recoverable:
                    self._mark_matched_sop_failed(
                        f"browser action failed: {str(data.get('error', 'unknown'))[:300]}"
                    )
                self._idle_rounds += 1
                return

            if tool_name in ("download", "ftp_download", "ftp_download_dir"):
                has_progress = True
                if not self._first_download_time:
                    self._first_download_time = datetime.now()
                    if self._task_start_time:
                        print(
                            f"🎯 [首次下载] 从任务开始到首次下载: "
                            f"{(self._first_download_time - self._task_start_time).total_seconds():.1f}s"
                        )
            elif tool_name == "browser":
                action = arguments.get("action", "")
                browser_downloads = data.get("downloads") or []
                if browser_downloads:
                    has_progress = True
                    if not self._first_download_time:
                        self._first_download_time = datetime.now()
                        if self._task_start_time:
                            print(
                                f"[first download] elapsed: "
                                f"{(self._first_download_time - self._task_start_time).total_seconds():.1f}s"
                            )
                elif action == "navigate":
                    new_url = data.get("url", "")
                    has_progress = bool(
                        data.get("state_changed")
                        or (new_url and new_url != self._last_browser_url)
                    )
                    if new_url:
                        self._last_browser_url = new_url
                elif action == "act":
                    has_progress = bool(
                        data.get("navigated")
                        or data.get("url_changed")
                        or data.get("state_changed")
                        or data.get("value_verified") is True
                        or data.get("_new_tab_content")
                        or data.get("recovered_to_safe_state")
                    )
                    if data.get("url"):
                        self._last_browser_url = data["url"]
                elif action == "snapshot":
                    has_progress = bool(data.get("state_changed"))
                    if data.get("url"):
                        self._last_browser_url = data["url"]
                elif action in ("back", "forward", "reload", "focus_tab"):
                    has_progress = bool(
                        data.get("state_changed")
                        or data.get("url_changed")
                        or data.get("recovered_to_safe_state")
                        or (
                            data.get("url")
                            and data.get("url") != self._last_browser_url
                        )
                    )
                    if data.get("url"):
                        self._last_browser_url = data["url"]
                elif action == "click_download":
                    has_progress = bool(
                        data.get("filename") or data.get("downloads")
                    )
                    if has_progress and not self._first_download_time:
                        self._first_download_time = datetime.now()
                        if self._task_start_time:
                            print(
                                f"[first download] elapsed: "
                                f"{(self._first_download_time - self._task_start_time).total_seconds():.1f}s"
                            )
            elif tool_name in (
                "write_file", "exec", "read_file", "list_dir",
                "validate_data_file", "task_summary", "get_datetime",
            ):
                has_progress = True
            elif tool_name == "memory_store":
                has_progress = True
        except Exception:
            pass

        if has_progress:
            self._idle_rounds = 0
        else:
            self._idle_rounds += 1

    def _format_tool_result(self, result: str, tool_name: str) -> str:
        try:
            data = json.loads(result)
            diagnostics = [
                item.get("code")
                for item in data.get("diagnostics", [])
                if isinstance(item, dict) and item.get("code")
            ]
            diagnostic_label = ",".join(diagnostics[:2])
            if not data.get('success', True):
                suffix = f" [{diagnostic_label}]" if diagnostic_label else ""
                return f"❌ {tool_name}: {data.get('error', '')[:80]}{suffix}"
            if tool_name == "browser":
                if diagnostics:
                    recovery = data.get("recovery", {})
                    status = recovery.get("status", "") if isinstance(recovery, dict) else ""
                    status_text = f" → {status}" if status else ""
                    return f"⚠️ browser: {diagnostic_label}{status_text}"
                action = data.get("action", "")
                url = data.get("url", "")[:40]
                if "downloads" in data:
                    return f"⬇ 下载 {len(data['downloads'])} 个文件"
                if "total_count" in data:
                    return f"👁️ {data['total_count']} 元素 (空间感知DOM)"
                if "navigated" in data:
                    return f"🌐 → {url}"
                if "tabs" in data:
                    return f"📑 {data.get('count', 0)} 个标签页"
                return f"✅ browser.{action}"
            fmt = {
                'download': lambda d: f"✅ {d.get('filename')} ({d.get('size_mb', 0)} MB)",
                'ftp_download': lambda d: f"✅ FTP: {d.get('filename')}",
                'web_search': lambda d: f"✅ {d.get('count', 0)} 结果",
                'memory_store': lambda d: f"💾 {d.get('key', '')}",
                'memory_recall': lambda d: f"💭 {d.get('count', 0)} 条",
            }
            return fmt.get(tool_name, lambda d: f"✅ {tool_name}")(data)
        except Exception:
            return result[:200]

    def _extract_vision_payload(self, result: str, tool_name: str,
                                arguments: Dict = None) -> Optional[Dict[str, str]]:
        """★ v5.1: 纯文本模式 — 提取 SOP/凭证/布局信息，通过文本注入，不再使用截图"""
        arguments = arguments or {}

        sop_guide = ""
        sop_hint = ""
        login_hint = ""
        credentials_hint = ""
        data = {}

        # ★ 提取最初的用户指令（主线任务）
        main_task = ""
        for msg in self.messages:
            if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                main_task = msg.get("content")
                break

        try:
            data = json.loads(result)
            sop_guide = data.get("site_operation_guide", "")
            sop_hint = data.get("_hint", "")
            login_hint = data.get("login_hint", "")
            credentials_hint = data.get("credentials_hint", "")
        except Exception:
            pass

        # ★★★ v5.1: 所有模型统一走纯文本注入路径 ★★★
        text_parts = []
        if main_task:
            short_task = main_task[:200] + "..." if len(main_task) > 200 else main_task
            text_parts.append(f"🎯 主线任务提醒：【{short_task}】")

        # ★ 空间感知DOM: 注入页面布局摘要 (仅当 som_enabled 时)
        layout_summary = data.get("layout_summary", "") if isinstance(data, dict) else ""
        if layout_summary and self.som_enabled:
            text_parts.append(f"📐 页面布局概览: {layout_summary}")
            text_parts.append(
                "💡 提示: 每个元素的 position 字段格式为 '(x,y) 宽x高'，"
                "context 字段表示元素所在的页面区域(如 nav/form/dialog)。"
                "请利用这些信息判断元素的空间位置和层级关系。"
            )

        if login_hint:
            text_parts.append(login_hint)
        if credentials_hint:
            text_parts.append(credentials_hint)
        if sop_guide:
            text_parts.append(f"{sop_hint}\n{sop_guide}")

        if text_parts:
            self._pending_text_injection = "\n\n".join(text_parts)

        # ★ 纯语言模型模式: 永远不返回视觉 payload
        return None

    # ==================== 核心对话 ====================

    async def chat(self, user_message: str, on_token=None,
                   on_tool_start=None, on_tool_end=None) -> str:
        # ★ 同步消融开关
        self._sync_ablation_to_executor()
        self._refresh_system_prompt()

        # ★ 初始化待注入文本
        self._pending_text_injection = ""

        if not self._task_start_time:
            self._task_start_time = datetime.now()
        if not self._current_user_task:
            self._current_user_task = user_message[:200]

        # ★★★ v4.4 关键新增: 任务起始记忆预取 ★★★
        await self._prefetch_memory_for_task(user_message)

        # 上下文注入
        ctx_fingerprint = self.tool_executor.short_memory.get_fingerprint()
        enriched = user_message
        if ctx_fingerprint != self._last_ctx_fingerprint:
            ctx = self.tool_executor.short_memory.get_context_summary()
            if ctx and ctx != "（暂无上下文）":
                enriched = f"{user_message}\n\n[会话上下文: {ctx}]"
                self._last_ctx_fingerprint = ctx_fingerprint

        self.messages.append({"role": "user", "content": enriched})

        full_response = ""
        tool_rounds = 0

        while tool_rounds < self.config.max_tool_rounds:
            tool_rounds += 1
            remaining_rounds = self.config.max_tool_rounds - tool_rounds
            if remaining_rounds <= 5 and not self._step_budget_warning_sent:
                self.messages.append({
                    "role": "user",
                    "content": (
                        f"[执行监测: STEP_BUDGET_LOW] 仅剩 {remaining_rounds} 个工具轮次。"
                        "请核对当前目标、已完成节点和阻塞原因；停止重复操作，必要时改用其他路径。"
                    ),
                })
                self._step_budget_warning_sent = True
            self._trim_messages_safely()

            try:
                if self.config.stream and on_token:
                    response = self.client.chat.completions.create(
                        model=self.config.model, messages=self.messages,
                        tools=TOOLS_SCHEMA, max_tokens=self.config.max_tokens,
                        temperature=self.config.temperature, stream=True,
                        **reasoning_request_kwargs(self.config),
                    )
                    collected_content, collected_reasoning, collected_tool_calls = "", "", []
                    for chunk in response:
                        if not chunk.choices:
                            continue
                        delta = chunk.choices[0].delta
                        if not delta:
                            continue
                        reasoning_delta = extract_reasoning_content(delta)
                        if reasoning_delta:
                            collected_reasoning += reasoning_delta
                        if delta.content:
                            collected_content += delta.content
                            on_token(delta.content)
                        if delta.tool_calls:
                            for tc in delta.tool_calls:
                                if tc.index is not None:
                                    while len(collected_tool_calls) <= tc.index:
                                        collected_tool_calls.append({
                                            "id": "", "type": "function",
                                            "function": {"name": "", "arguments": ""},
                                        })
                                    if tc.id:
                                        collected_tool_calls[tc.index]["id"] = tc.id
                                    if tc.function:
                                        if tc.function.name:
                                            collected_tool_calls[tc.index]["function"]["name"] = tc.function.name
                                        if tc.function.arguments:
                                            collected_tool_calls[tc.index]["function"][
                                                "arguments"] += tc.function.arguments
                else:
                    response = self.client.chat.completions.create(
                        model=self.config.model, messages=self.messages,
                        tools=TOOLS_SCHEMA, max_tokens=self.config.max_tokens,
                        temperature=self.config.temperature, stream=False,
                        **reasoning_request_kwargs(self.config),
                    )
                    msg = response.choices[0].message
                    collected_content = msg.content or ""
                    collected_reasoning = extract_reasoning_content(msg)
                    collected_tool_calls = []
                    if msg.tool_calls:
                        for tc in msg.tool_calls:
                            collected_tool_calls.append({
                                "id": tc.id, "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                },
                            })
                    if hasattr(response, 'usage') and response.usage:
                        self.stats["tokens_used"] += response.usage.total_tokens

                if not collected_tool_calls:
                    collected_content, text_tool_calls = self._extract_text_tool_calls(collected_content or "")
                    if text_tool_calls:
                        collected_tool_calls = text_tool_calls

                if collected_reasoning:
                    self._record_reasoning(collected_reasoning)
                asst = {"role": "assistant", "content": collected_content or ""}
                if collected_tool_calls:
                    asst["tool_calls"] = collected_tool_calls
                self.messages.append(asst)
                full_response += collected_content or ""
            except Exception as e:
                err_msg = str(e)
                if "context length" in err_msg.lower() or "maximum" in err_msg.lower():
                    system_msg = self.messages[0]
                    half = max(6, len(self.messages) // 2)
                    self.messages = [system_msg] + self.messages[-half:]
                    self._purge_old_images(keep_last_n=0)
                    self._compress_old_tool_results(keep_recent_n=2)
                    while len(self.messages) > 2 and self.messages[1].get("role") == "tool":
                        self.messages.pop(1)
                    continue
                err = f"\n\n❌ [{self.config.model_provider.name}] API错误: {e}"
                if on_token:
                    on_token(err)
                self.messages.append({"role": "assistant", "content": err.strip()})
                return err.strip()

            if not collected_tool_calls:
                await self._on_task_complete()
                break

            vision_payload = None  # ★ v5.1: 保留变量兼容性，始终为 None
            self._pending_text_injection = ""  # ★ 重置

            for tc in collected_tool_calls:
                tn = tc["function"]["name"]
                try:
                    ta = json.loads(tc["function"]["arguments"])
                except Exception:
                    ta = {}
                if on_tool_start:
                    on_tool_start(tn, ta)
                self.stats["tool_calls"] += 1
                try:
                    res = await self.tool_executor.execute_tool(tn, ta)
                except Exception as e:
                    res = json.dumps({"success": False, "error": str(e)}, ensure_ascii=False)

                res = await self._monitor_and_recover(tn, ta, res)

                if tn in ("download", "ftp_download", "ftp_download_dir"):
                    try:
                        d = json.loads(res)
                        if d.get("success"):
                            self.stats["downloads"] += 1
                            if tn == "ftp_download_dir" and d.get("is_dir_download"):
                                self._ftp_dir_download_completed = True
                                self._ftp_dir_download_info = {
                                    k: d.get(k, 0)
                                    for k in ("total_files", "total_size_gb", "total_size_mb")
                                }
                    except Exception:
                        pass
                elif tn == "browser":
                    try:
                        d = json.loads(res)
                        browser_downloads = d.get("downloads") or []
                        if browser_downloads:
                            self.stats["downloads"] += len(browser_downloads)
                            if not self._first_download_time:
                                self._first_download_time = datetime.now()
                        elif (ta.get("action") == "click_download"
                              and d.get("success")
                              and d.get("filename")):
                            self.stats["downloads"] += 1
                            if not self._first_download_time:
                                self._first_download_time = datetime.now()
                    except Exception:
                        pass

                if tn == "memory_store":
                    try:
                        if json.loads(res).get("success"):
                            self._refresh_system_prompt()
                    except Exception:
                        pass

                if on_tool_end:
                    on_tool_end(tn, self._format_tool_result(res, tn))

                self._check_progress(tn, res, ta)
                slimmed_result = self._slim_result(res)
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": slimmed_result,
                })
                if tn == "browser":
                    self._drop_historical_dom_results()

                # ★ v5.1: 调用以触发文本注入 (_pending_text_injection)，返回值始终为 None
                self._extract_vision_payload(res, tn, ta)

            loop_warning = self._detect_loop(collected_tool_calls)
            if loop_warning:
                self.messages.append({"role": "user", "content": loop_warning})
                if self._idle_rounds >= 8:
                    self.messages.append({
                        "role": "user",
                        "content": "[系统强制指令] 请立即停止工具调用，汇报当前状态。",
                    })
                    try:
                        sr = self.client.chat.completions.create(
                            model=self.config.model, messages=self.messages,
                            max_tokens=self.config.max_tokens,
                            temperature=self.config.temperature, stream=False,
                        )
                        sc = sr.choices[0].message.content or ""
                        sc, _blocked_text_calls = self._extract_text_tool_calls(sc)
                        self.messages.append({"role": "assistant", "content": sc})
                        full_response += "\n\n⚠️ **任务遇到困难**\n\n" + sc
                    except Exception:
                        full_response += "\n\n⚠️ 任务反复尝试未能成功。"
                    self._mark_matched_sop_failed("task stopped after repeated no-progress warnings")
                    break

            # ★★★ v5.1: 统一文本注入 (纯语言模型模式，不再发送图片) ★★★
            if collected_tool_calls:
                tool_names = [
                    tc.get("function", {}).get("name", "")
                    for tc in collected_tool_calls
                ]
                has_browser = any(tn == "browser" for tn in tool_names)
                if has_browser:
                    text_inject = self._build_browser_followup_message(
                        self._last_browser_url or "(unknown)"
                    )
                    self.messages.append({"role": "user", "content": text_inject})
                elif self._pending_text_injection:
                    self.messages.append({
                        "role": "user",
                        "content": f"📖 【参考信息更新】\n{self._pending_text_injection}",
                    })

            if self._ftp_dir_download_completed:
                info = self._ftp_dir_download_info
                self._ftp_dir_download_completed = False
                self._ftp_dir_download_info = {}
                self.messages.append({
                    "role": "user",
                    "content": (
                        f"[系统提示: FTP目录下载已启动！"
                        f"{info.get('total_files', '?')}文件。请立即总结。]"
                    ),
                })

        if tool_rounds >= self.config.max_tool_rounds and collected_tool_calls:
            task_failed_by_limit = self.stats.get("downloads", 0) <= 0
            if task_failed_by_limit:
                self._mark_matched_sop_failed("task stopped because the tool-round limit was reached before any download completed")
            self.messages.append({
                "role": "user",
                "content": "[执行诊断: STEP_BUDGET_EXHAUSTED] 工具轮数耗尽，请总结当前完成状态和阻塞原因。",
            })
            try:
                sr = self.client.chat.completions.create(
                    model=self.config.model, messages=self.messages,
                    max_tokens=self.config.max_tokens,
                    temperature=self.config.temperature, stream=False,
                )
                sc = sr.choices[0].message.content or ""
                sc, _blocked_text_calls = self._extract_text_tool_calls(sc)
                self.messages.append({"role": "assistant", "content": sc})
                full_response += "\n\n📋 **任务总结**\n\n" + sc
            except Exception:
                full_response += f"\n\n⚠️ 工具轮数耗尽({self.config.max_tool_rounds})。"
            if not task_failed_by_limit:
                await self._on_task_complete()

        self._print_task_stats()
        return full_response

    def get_stats(self):
        return {
            **self.stats,
            "message_count": len(self.messages),
            "estimated_tokens": self._estimate_total_tokens(),
            "token_budget": self.config.effective_max_context_tokens,
            "download_history": self.tool_executor.download_history[-10:],
            "current_task_dir": str(self.tool_executor.task_manager.current_task_dir or ""),
            "task_files": self.tool_executor.task_manager.task_files,
            "current_model": self.get_current_model_info(),
            "proxy": self.get_proxy_info(),
        }

    def export_history(self):
        return json.dumps(self.messages, ensure_ascii=False, indent=2)


class SyncGeoNavigator:
    def __init__(self, config=None):
        self.agent = GeoNavigator(config)
        self._loop = None

    def _get_loop(self):
        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop

    def chat(self, msg, **kw):
        return self._get_loop().run_until_complete(self.agent.chat(msg, **kw))

    def reset(self):
        self.agent.reset()

    def close(self):
        if self._loop:
            self._loop.run_until_complete(self.agent.close())
            self._loop.close()

    def get_stats(self):
        return self.agent.get_stats()

    def switch_model(self, key):
        return self.agent.switch_model(key)

    def set_proxy(self, url, enabled=True):
        return self.agent.set_proxy(url, enabled)